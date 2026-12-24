# Implicit state machines in pi-browser-harness

Catalog made on `origin/main` (04bcb8e). Line references are by function name.

Severity: P1 wrong behaviour with real impact, P2 wrong behaviour in a reachable situation, P3 latent or cosmetic.

## 1. Owned tab (`src/controller.ts`, `Controller.tabs`)

- **States per tab id:** `unknown` -> `owned` -> `unknown`. There is no explicit record; "owned" is membership in a `Map<string, {endpoint, target, session}>`.
- **Events and transitions**

| event | from | to | notes |
| --- | --- | --- | --- |
| `open` returns `{target, session}` | unknown | owned | identity recorded **before** the follow-up navigate, so a failed navigate still leaves an owned tab (tested) |
| `close` returns `{success: true}` | owned | unknown | any other reply throws and the tab stays owned |
| `close` fails with CDP "No target with given id" | owned | unknown | **new**: the browser no longer has the tab |
| page action finds the target gone (closed by a person, by its page or by section 6) | owned | unknown | the reply says so |
| page action finds the session gone (daemon or tunnel ended) | owned | owned | attached again by the same target ID, with a new session; `note` in the reply |
| page action on a tab not in the map | unknown | unknown | rejected before transport ("never adopt personal tabs") |

- **Invariants:** at most 16 owned tabs; every page action carries the endpoint, target and session recorded at open; one controller per Pi session id (`src/index.ts` `sessions`, at most 32).
- **Findings**
  - **BH-1 (P2, fixed).** An owned tab the browser no longer had (user closed it by hand, it crashed) could never leave the map: `close` goes to `Target.closeTarget`, the browser answers "No target with given id found", the controller reports `outcome_uncertain` and keeps the handle. The dead handle stayed in `status.tabs`, counted against the 16-tab limit and made `open` refuse once 16 had accumulated. Fix: that CDP answer on `close` releases ownership (closing an absent target changes nothing, so releasing is safe); every other close failure (timeout, abort, transport) still keeps the handle as uncertain. Test: `a tab the browser no longer has is released on close instead of staying owned forever`.
  - BH-2 (P3, catalogued). If the bridge is killed (deadline/abort) after `Target.createTarget` ran but before its reply, the tab exists in the browser but is not recorded: an unowned orphan the controller will never address. Unavoidable without a server-side marker (`BH_TAB_MARKER` is deliberately off); the response says `outcome_uncertain`.
  - BH-3 (P3, catalogued). `sessions` in `src/index.ts` has a hard cap of 32 controllers (its bridge worker is ended on `session_shutdown`, see section 3); after 32 distinct sessions in one Pi process the tool throws for new ones until reload. Intentional: dropping a controller would lose the handles of tabs still open ("reload only after finishing existing browser work").
  - BH-4 (P3, catalogued). `busy`, `acquired` and `dispatched` are set by the same statement; `busy` is the instance lock, the other two are call-local and only choose the error wording and whether `finally` releases the lock. They never disagree, so they were left as they are.

## 2. Session operation lock (`Controller.busy`)

- **States:** free / busy. `status` and `read` do not take it (they never touch the browser); `open` and page actions take it, so a second call is refused ("Serialize interactions"), never queued. Released in `finally` only by the call that took it (`acquired`), tested by `parallel request cannot retarget or release another operation lock`. Explicit and correct. No findings.

## 3. Bridge process (`src/bridge-worker.ts`, `BridgeSession`; one-shot path `src/client.ts`, `bridge`)

- **States per (session, endpoint):** absent -> starting (hello answered `ready`) -> idle <-> busy (one request in flight) -> `ended` (EOF, exit 0) or `killed` (deadline, abort, crash, bad reply, grace expired). A killed or exited worker is replaced, never reused.
- **Transitions:** before every dispatch the worker must answer a ping within 2 s; otherwise it is killed and a fresh one starts, so an action is never sent to a dead worker and nothing is replayed. A crash, deadline, abort, reply over 8 MiB or non-protocol output during a request kills the worker and reports the action as outcome uncertain; the next action starts a fresh worker. `close()` sends EOF and kills the worker only if it ignores EOF for 3 s.
- **Mechanism:** `python/bridge.py --serve` runs `serve()`: a hello with the endpoint, then requests carrying an `id` (ping answered without touching the browser). Each action runs the same endpoint check and daemon self-heal as the one-shot path (`prepare`). The one-shot `client.ts` `bridge` remains for the benchmark baseline and the smoke test.
- **Findings**
  - BH-5 (P3, measured on this Windows host). Killing a worker ends its venv launcher and its interpreter child (three runs). The upstream daemon the worker started outlives the kill, as designed: the next worker reuses it (same daemon pid), and a daemon replaced under a live worker is reached without restarting it (new daemon pid, same worker). Not verified under other console or job setups.
  - **BH-6 (P3, fixed).** `python/bridge.py` had a `shutdown` action the controller's field table did not allow: a dead branch from the TypeScript side. Fix: removed the `shutdown` branch from `Worker.dispatch` and its `prepare` guard in `serve`; host teardown continues via stdin EOF (`Worker.close_all` and `Worker.release_daemon`). Test: `test_shutdown_action_is_rejected_as_unknown`.
  - BH-7 (P3, fixed on POSIX). `startup_lock` used a non-blocking OS lock: two sessions opening on the same endpoint at the same instant made one of them fail with a lock error (`Resource temporarily unavailable`). The shared start of section 4 releases its waiting sessions together, so it hit this every time. Fix: `flock` now waits, bounded by the host deadline. Windows keeps the non-blocking lock. The smoke covers it on Linux.

  - BH-11 (P3, new). An idle worker lives until its session shuts down. Measured resident size: about 43 MB (launcher, helper, interpreter). Controllers are capped at 32, so the worst case is about 1.4 GB of idle workers. No idle reaping yet.

## 4. Local browser record (`scripts/browser.mjs`: `browser.json`, `start`, `stop`)

- **States (persisted in `$PI_BROWSER_HARNESS_HOME/browser.json`):** absent -> recorded (written after the browser answered `/json/version` with its identity) -> absent (written by `stop` after closure is verified). The record holds `{endpoint, ws, profile, pid}`; a browser found alive on its profile is recorded without `pid`.
- **Transitions:** `start`: absent -> the profile's DevToolsActivePort names a live browser of the same identity -> recorded (`running`); else absent -> launch -> readiness (DevToolsActivePort, version identity) -> recorded; recorded -> identity check -> `running`. On Linux an `open` without endpoint runs `start` when nothing answers (`startShared`: one start in flight per process). `stop`: recorded -> identity check -> `Browser.close` -> wait until the endpoint refuses -> unlink. Idle close (`closeIdle`, run by the extension every minute): recorded and unused for `PI_BROWSER_HARNESS_IDLE_MINUTES` (default 30; last use = newer mtime of `last-used`, touched before and after each page action, or of `browser.json`) -> identity check -> the same verified close as `stop`; another identity is left running (`refused`).
- **Findings**
  - **BH-8 (P2, fixed).** The record was read back and trusted: `start` and `stop` both did `await version(saved.endpoint)` and let any failure propagate. After the browser was closed by hand, crashed or the machine restarted, the record named a dead endpoint: `start` failed with `fetch failed`, `stop` failed the same way, and neither removed the record, so the CLI could never start or stop again until someone deleted `browser.json` by hand. Fix: `recordedBrowser()` treats a connection **refusal** (the same proof `waitForClosed` already requires) as "browser gone", removes the stale record and lets `start` launch a new browser / `stop` report `not_running`; resets, timeouts and an identity mismatch are not proof and still stop with an error, record kept (a live browser at that port with another identity is never touched). Test: `a record whose endpoint refuses connections is stale and removed; other probe failures keep it`.
  - BH-9 (P3, catalogued). `status` reports `recorded` from the file alone, without probing, so it can say `recorded` for a dead browser until `start` or `stop` cleans it (BH-8). It is read-only by design.
  - **BH-12 (P2, fixed).** Nothing closed the browser once the work ended: on 03-04/11 an Edge started at 17:34 for one task kept 13 `msedge.exe` processes running until the operator found them the next night. Fix: idle close above. Tests: `an idle recorded browser is closed after the idle window; recent use, another identity or zero keep it`, `a browser started but never used counts its idle time from the launch record`, and the lifecycle test (page actions restart the idle clock, `status` does not).
  - BH-10 (P3, catalogued). Two concurrent `start` commands (separate processes; opens of one Pi process share a start) both see no record and both launch; the second write wins and the first browser is left without a record. Needs a start lock; not worth it for a manual CLI. A readiness failure after launch used to leave that browser running without a record too (**fixed**): `start` now ends the process tree it launched (`taskkill /T` on Windows, the process group elsewhere) and its error says whether the browser was closed, had already exited or could not be confirmed closed (with the pid). Tests (`test/browser-start.test.mjs`): `a launch that never becomes ready ends the browser it started, children included, and leaves no record` and the three after it.

## 5. Result receipts (`Controller.receipts`)

FIFO of 8 results; unknown or expired receipts and bad offsets are errors, not empty reads. Explicit and tested. No findings.

## 6. Tab record (`src/tabs.ts`, `tabs/<target>.json` in the state folder)

- **States per tab:** absent -> recorded by `open` (endpoint or ssh host; the file's mtime is the last action) -> absent when `close` succeeds or the tab went 24 hours without an action.
- **Transitions:** the extension's minute check asks the browser to close each tab past the window (`/json/close/<target>`); on another PC, only one still at the address the last action left it at, because a person may have gone on with it. Closed, unknown there, or a loopback browser that refuses connections: the record goes. Any other answer, such as another PC that is off: the record stays and is looked at again a day later. Tabs without a record are never closed.

## Summary

| machine | states | explicitness before | after | findings |
| --- | --- | --- | --- | --- |
| Owned tab | unknown / owned | map membership, one writer per transition | map membership + "target gone" release | BH-1 P2 fixed, BH-2 P3, BH-3 P3, BH-4 P3 |
| Session operation lock | free / busy | one flag, released by owner only | unchanged | none |
| Bridge process | one process per action (before), one worker per session: starting / idle / busy / ended / killed | `failure` string + listeners | ping before dispatch, replace on kill, EOF on close | BH-5 P3 (measured), BH-6 P3 fixed, BH-7 P3, BH-11 P3 |
| Local browser record | absent / recorded | persisted JSON read unvalidated | stale record detected by connection refusal | BH-8 P2 fixed, BH-9 P3, BH-10 P3 |
| Result receipts | up to 8 | explicit | unchanged | none |

Not run here: `browser-smoke` (launches a real local browser) and the real CDP error text of BH-1 was matched from Chromium's documented message; the controller test uses a fake transport that raises it.
