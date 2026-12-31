import { spawn, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, writeFileSync, unlinkSync, openSync, closeSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { join, posix, resolve, win32 } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const home = process.env.PI_BROWSER_HARNESS_HOME ?? join(homedir(), '.cache', 'pi-browser-harness');
export const record = join(home, 'browser.json');
/** Touched by every browser_harness page action; its mtime is the browser's last use. */
export const activity = join(home, 'last-used');
/** One file per tab `browser_harness` opened and did not close yet. */
export const tabs = join(home, 'tabs');
export async function version(endpoint) {
  const res = await fetch(endpoint + '/json/version', { signal: AbortSignal.timeout(1500), redirect: 'error' });
  if (!res.ok) throw new Error('CDP version HTTP ' + res.status);
  return res.json();
}
/** Chromium builds Playwright downloaded (`npx playwright install chromium`), newest first. */
export function playwrightChromium(root = join(homedir(), '.cache', 'ms-playwright'), list = readdirSync) {
  let builds;
  try { builds = list(root).filter(name => /^chromium-\d+$/.test(name)); } catch { return []; }
  builds.sort((a, b) => Number(b.slice(9)) - Number(a.slice(9)));
  return builds.flatMap(build => ['chrome-linux-arm64', 'chrome-linux'].map(dir => join(root, build, dir, 'chrome')));
}
function envValue(env, name) {
  if (!env) return '';
  if (env[name] !== undefined) return env[name];
  const lower = name.toLowerCase();
  const key = Object.keys(env).find(k => k.toLowerCase() === lower);
  return key ? env[key] : '';
}
function isFile(path) {
  try { return statSync(path).isFile(); } catch { return false; }
}
function resolveFromPath(name, available, env = process.env, platform = process.platform) {
  if (!name || /[\\/]/.test(name)) return null;
  const pathImpl = platform === 'win32' ? win32 : posix;
  const sep = platform === 'win32' ? ';' : ':';
  const dirs = envValue(env, 'PATH').split(sep).map(d => d.trim().replace(/^"|"$/g, '')).filter(Boolean);
  let names = [name];
  if (platform === 'win32') {
    const rawExts = (envValue(env, 'PATHEXT') || '.COM;.EXE;.BAT;.CMD')
      .split(';').map(e => e.trim()).filter(Boolean).map(e => e.startsWith('.') ? e : '.' + e);
    const hasExt = rawExts.some(ext => name.toLowerCase().endsWith(ext.toLowerCase()));
    if (!hasExt) {
      const exts = [...new Set(rawExts.flatMap(ext => [ext, ext.toLowerCase()]))];
      names = [...exts.map(ext => name + ext), name];
    }
  }
  const check = available === existsSync ? isFile : available;
  for (const dir of dirs) {
    for (const candidate of names) {
      const full = pathImpl.join(dir, candidate);
      if (check(full)) return full;
    }
  }
  return null;
}
function resolveExplicitExecutable(selected, available, env, platform, missingMessage) {
  if (available(selected)) return selected;
  const onPath = resolveFromPath(selected, available, env, platform);
  if (onPath) return onPath;
  throw new Error(missingMessage + selected);
}
export function executable(selected = process.env.PI_BROWSER_HARNESS_EXECUTABLE, available = existsSync, extra = playwrightChromium(), env = process.env, platform = process.platform) {
  if (selected) {
    return resolveExplicitExecutable(selected, available, env, platform, 'Configured browser executable does not exist: ');
  }
  const candidates = [
    platform === 'win32' ? 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe' : undefined,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', ...extra];
  const found = candidates.find(p => p && available(p));
  if (!found) throw new Error('Set PI_BROWSER_HARNESS_EXECUTABLE to an installed Edge/Chrome executable.');
  return found;
}
export async function waitForVersion(endpoint, expectedPath, probe = version, wait = delay, deadline = Date.now() + 15000) {
  let failure;
  while (Date.now() < deadline) {
    let info;
    try { info = await probe(endpoint); }
    catch (error) { failure = error; await wait(150); continue; }
    if (new URL(info.webSocketDebuggerUrl).pathname !== expectedPath) throw new Error('Profile CDP identity mismatch.');
    return info;
  }
  throw new Error('Browser CDP readiness failed (browser not relaunched): ' + (failure?.message ?? 'deadline'));
}
/**
 * The browser recorded in `file`, if any. A record whose endpoint refuses connections names a browser that is gone
 * (closed by hand, crashed, machine restarted): nothing listens there, so the stale record is removed and `gone` is set.
 * Any other probe failure is not proof and is rethrown with the record kept.
 */
export async function recordedBrowser(file, probe = version) {
  if (!existsSync(file)) return {};
  const saved = JSON.parse(readFileSync(file, 'utf8'));
  try { return { saved, current: await probe(saved.endpoint) }; }
  catch (error) {
    if (error.cause?.code !== 'ECONNREFUSED') throw error;
    unlinkSync(file);
    return { saved, gone: true };
  }
}
// external: Windows may return EBUSY or partial contents while Chromium writes DevToolsActivePort.

export function readActivePort(file, read = readFileSync) {
  let text;
  try { text = read(file, 'utf8'); }
  catch (error) { if (['ENOENT', 'EBUSY', 'EPERM', 'EACCES'].includes(error.code)) return null; throw error; }
  const [port, path] = text.trim().split(/\r?\n/);
  return /^\d+$/.test(port ?? '') && path?.startsWith('/devtools/browser/') ? { port, path } : null;
}
// external: Windows can retain Chrome headless windows after exit; chrome-headless-shell avoids them.



export function headlessExecutable(selected = process.env.PI_BROWSER_HARNESS_HEADLESS_EXECUTABLE, cache = join(homedir(), '.cache', 'headless-shell'), available = existsSync, env = process.env, platform = process.platform) {
  if (selected) {
    return resolveExplicitExecutable(selected, available, env, platform, 'Configured headless browser executable does not exist: ');
  }
  const root = join(cache, 'chrome-headless-shell');
  const exe = platform === 'win32' ? 'chrome-headless-shell.exe' : 'chrome-headless-shell';
  const dirs = path => readdirSync(path, { withFileTypes: true }).filter(e => e.isDirectory()).map(e => e.name);
  const builds = existsSync(root) ? dirs(root).flatMap(build => dirs(join(root, build))
    .map(dir => join(root, build, dir, exe)).filter(p => existsSync(p))
    .map(path => ({ path, version: (build.match(/\d+(?:\.\d+)*/)?.[0] ?? '0').split('.').map(Number) }))) : [];
  builds.sort((a, b) => { for (let i = 0; i < 4; i++) if ((a.version[i] ?? 0) !== (b.version[i] ?? 0)) return (b.version[i] ?? 0) - (a.version[i] ?? 0); return 0; });
  return builds[0]?.path ?? null;
}
// external: A fresh Chromium ephemeral port prevents attachment to an existing personal CDP endpoint.

/**
 * PI_BROWSER_HARNESS_DISABLE_GPU=1 keeps a headless run off the GPU, whose process crashes under load on shared runners.
 * PI_BROWSER_HARNESS_PROXY (for example socks5://127.0.0.1:1080) sends all browser traffic through that proxy.
 */
export function browserArgs(profile, headless, env = process.env, major = null, blood = false) {
  // external: Blood takes Chrome's flag names after `serve --cdp`; only a shared browser keeps cookies in the profile.
  if (blood) return ['serve', '--cdp', '--shared', '--remote-debugging-port=0', '--user-data-dir=' + profile,
    ...(env.PI_BROWSER_HARNESS_PROXY ? ['--proxy-server=' + env.PI_BROWSER_HARNESS_PROXY] : [])];
  return ['--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', '--user-data-dir=' + profile, '--no-first-run', '--no-default-browser-check',
    // external: Google sign-in and Cloudflare refuse a browser whose navigator.webdriver is true.
    '--disable-blink-features=AutomationControlled',
    ...(env.PI_BROWSER_HARNESS_PROXY ? ['--proxy-server=' + env.PI_BROWSER_HARNESS_PROXY] : []),
    ...(headless ? ['--headless=new'] : []), ...(headless && env.PI_BROWSER_HARNESS_DISABLE_GPU === '1' ? ['--disable-gpu'] : []),
    // external: Cloudflare blocks the HeadlessChrome user agent; the normal one keeps the browser's own major version.
    ...(headless && major ? ['--user-agent=' + normalUserAgent(major)] : []), 'about:blank'];
}

export function normalUserAgent(major, platform = process.platform) {
  const os = platform === 'win32' ? 'Windows NT 10.0; Win64; x64' : platform === 'darwin' ? 'Macintosh; Intel Mac OS X 10_15_7' : 'X11; Linux x86_64';
  return `Mozilla/5.0 (${os}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`;
}

/**
 * The browser's major version, or null when unknown (the user agent then stays as it is).
 * external: Windows Chrome and Edge ignore `--version` and open a window, so on Windows only chrome-headless-shell,
 * which carries its version in its cache path, gets one.
 */
export function majorVersion(exe, platform = process.platform, run = spawnSync, timeout = 10000) {
  // external: A wrapper script may ignore SIGTERM; SIGKILL keeps a stuck probe from blocking the launch.
  if (platform !== 'win32') return run(exe, ['--version'], { encoding: 'utf8', timeout, killSignal: 'SIGKILL', stdio: ['ignore', 'pipe', 'ignore'] }).stdout?.match(/(\d+)\.\d+\.\d+\.\d+/)?.[1] ?? null;
  return exe.replaceAll('\\', '/').match(/\/chrome-headless-shell\/[a-z0-9]+-(\d+)\.\d+\.\d+\.\d+\//)?.[1] ?? null;
}

/** Blood (github.com/context-dot-dev/blood-browser): a light headless browser that speaks CDP. */
export const isBlood = exe => typeof exe === 'string' && /(^|[\\/])blood-browser(\.exe)?$/i.test(exe);

/** Normalized browser engine label for persisted launch metadata. */
export function browserEngine(exe) {
  if (isBlood(exe)) return 'blood';
  if (typeof exe === 'string' && /(^|[\\/])chrome-headless-shell(\.exe)?$/i.test(exe)) return 'chrome-headless-shell';
  return 'chromium';
}

/** Resolves the browser executable, engine label, and effective headless state for a launch request. */
export function resolveLaunch(headless, env = process.env, platform = process.platform, io = {}) {
  const { available = existsSync, extra = playwrightChromium(), headlessCache } = io;
  const selected = env.PI_BROWSER_HARNESS_EXECUTABLE;
  const selectedHeadless = env.PI_BROWSER_HARNESS_HEADLESS_EXECUTABLE;
  const selectedBlood = Boolean(selected && isBlood(selected));
  const requestedHeadless = Boolean(headless || noDisplay(platform, env) || selectedBlood);
  const exe = (requestedHeadless && !selectedBlood && headlessExecutable(selectedHeadless, headlessCache, available, env, platform))
    || executable(selected, available, extra, env, platform);
  const blood = selectedBlood || isBlood(exe);
  return { executable: exe, engine: browserEngine(exe), headless: requestedHeadless || blood, blood };
}

export function launchBrowser(profile, logFd, headless, env = process.env, spawnProcess = spawn, platform = process.platform, io = {}) {
  const target = resolveLaunch(headless, env, platform, io);
  const args = browserArgs(profile, target.headless, env, target.headless && !target.blood ? majorVersion(target.executable, platform) : null, target.blood);
  return spawnProcess(target.executable, args, { env, detached: true, stdio: ['ignore', 'ignore', logFd], windowsHide: target.headless || target.blood });
}

const alive = pid => { try { process.kill(pid, 0); return true; } catch (error) { return error.code !== 'ESRCH'; } };

function killTree(pid) {
  // external: Windows taskkill /T includes the browser child processes.
  if (process.platform === 'win32') return spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true }).status === 0;
  // external: A detached POSIX browser is a process group leader.
  try { process.kill(-pid, 'SIGKILL'); return true; } catch (error) { return error.code === 'ESRCH'; }
}

async function endLaunched(child, kill, confirmMs) {
  if (child.pid === undefined || child.exitCode !== null || child.signalCode !== null) return 'exited';
  const reported = kill(child.pid);
  const left = () => alive(child.pid) || (process.platform !== 'win32' && alive(-child.pid));
  for (let waited = 0; left() && waited < confirmMs; waited += 50) await delay(50);
  return reported && !left() ? 'closed' : 'unconfirmed';
}
const AFTER_FAILED_START = {
  closed: pid => `the browser this start opened (pid ${pid}) was closed; start can be run again.`,
  exited: pid => pid === undefined ? 'no browser process was started.' : `the browser process this start opened (pid ${pid}) had already exited.`,
  unconfirmed: pid => `the browser this start opened (pid ${pid}) could not be confirmed closed; inspect pid ${pid} before starting again.`,
};
/** A Linux host with no X11 or Wayland display (a server, a VM over SSH) can only run a headless browser. */
export function noDisplay(platform = process.platform, env = process.env) {
  return platform === 'linux' && !env.DISPLAY && !env.WAYLAND_DISPLAY;
}

// external: Chromium exits with code 21 when another browser holds the profile; the port file it left there is the only way to that browser.
async function browserOn(active) {
  const port = readActivePort(active);
  if (!port) return null;
  const endpoint = 'http://127.0.0.1:' + port.port;
  const info = await version(endpoint).catch(() => null);
  return info?.webSocketDebuggerUrl?.endsWith(port.path) ? { endpoint, ws: info.webSocketDebuggerUrl } : null;
}

function canonicalPath(path, platform = process.platform) {
  if (!path) return '';
  let normalized = path;
  if (platform === process.platform) {
    try { normalized = realpathSync.native(path); } catch { normalized = resolve(path); }
  } else {
    normalized = (platform === 'win32' ? win32 : posix).resolve(path);
  }
  return platform === 'win32' ? normalized.toLowerCase() : normalized;
}

function assertCompatibleRunning(saved, target, env, platform) {
  const mismatches = [];
  const requestedProfile = env.PI_BROWSER_HARNESS_PROFILE || undefined;
  const explicitExecutable = Boolean(env.PI_BROWSER_HARNESS_EXECUTABLE || (target.headless && env.PI_BROWSER_HARNESS_HEADLESS_EXECUTABLE));
  if (saved.executable) {
    if (target.executable && canonicalPath(saved.executable, platform) !== canonicalPath(target.executable, platform)) {
      mismatches.push('executable');
    } else if (saved.engine && target.engine && saved.engine !== target.engine) {
      mismatches.push('engine');
    }
  } else if (explicitExecutable) {
    mismatches.push('executable');
  }
  if (requestedProfile && saved.profile && canonicalPath(requestedProfile, platform) !== canonicalPath(saved.profile, platform)) {
    mismatches.push('profile');
  }
  if (saved.headless !== undefined && saved.headless !== target.headless) {
    mismatches.push('headless');
  }
  if (!mismatches.length) return;
  const runningSummary = `engine=${saved.engine ?? 'unknown'}, executable=${saved.executable ?? 'unknown'}, profile=${saved.profile ?? 'unknown'}, headless=${saved.headless ?? 'unknown'}`;
  const requestedSummary = `engine=${target.engine ?? 'unknown'}, executable=${target.executable ?? 'unknown'}, profile=${requestedProfile ?? saved.profile ?? '(auto)'}, headless=${target.headless}`;
  throw new Error(`Browser launch mismatch (${mismatches.join(', ')}): running (${runningSummary}) differs from requested (${requestedSummary}). Run "npm run browser -- stop" first, or set a separate PI_BROWSER_HARNESS_HOME.`);
}

function targetForStart(headless, env, platform, launch, resolveTarget) {
  if (resolveTarget) return resolveTarget(headless, env, platform);
  const explicit = Boolean(env.PI_BROWSER_HARNESS_EXECUTABLE || env.PI_BROWSER_HARNESS_HEADLESS_EXECUTABLE);
  try {
    return resolveLaunch(headless, env, platform);
  } catch (error) {
    if (launch !== launchBrowser && !explicit) {
      return { executable: null, engine: 'chromium', headless: Boolean(headless || noDisplay(platform, env)), blood: false };
    }
    throw error;
  }
}

/**
 * `io` is the test seam: `dir` holds the record and the profile, `launch` starts the process (it may be async),
 * `readyMs` bounds the wait for its debugging port, `kill` ends the launched tree when that wait fails and
 * `confirmMs` bounds the wait for that tree to be gone.
 */
export async function start(headless, io = {}) {
  // external: A cold Chromium launch can take over 15 seconds to write DevToolsActivePort.
  const { dir = home, launch = launchBrowser, readyMs = 45000, kill = killTree, confirmMs = 2000, env = process.env, platform = process.platform, resolveTarget } = io;
  const effectiveHeadless = Boolean(headless || noDisplay(platform, env));
  const target = targetForStart(effectiveHeadless, env, platform, launch, resolveTarget);
  const metadata = { executable: target.executable, engine: target.engine, headless: target.headless };
  const file = join(dir, 'browser.json');
  const { saved, current, gone } = await recordedBrowser(file);
  if (saved && !gone) {
    if (current.webSocketDebuggerUrl !== saved.ws) throw new Error('Browser identity mismatch; refused to reuse. Inspect browser.json without killing other processes.');
    assertCompatibleRunning(saved, target, env, platform);
    return {
      status: 'running',
      endpoint: saved.endpoint,
      profile: saved.profile,
      ...(saved.executable !== undefined ? { executable: saved.executable } : {}),
      ...(saved.engine !== undefined ? { engine: saved.engine } : {}),
      ...(saved.headless !== undefined ? { headless: saved.headless } : {}),
    };
  }
  mkdirSync(dir, { recursive: true });
  const { mkdtempSync, rmSync } = await import('node:fs');
  const profile = env.PI_BROWSER_HARNESS_PROFILE || mkdtempSync(join(dir, 'profile-'));
  mkdirSync(profile, { recursive: true });
  const active = join(profile, 'DevToolsActivePort');
  const live = await browserOn(active);
  if (live) {
    writeFileSync(file, JSON.stringify({ ...live, profile, ...metadata }, null, 2));
    return { status: 'running', endpoint: live.endpoint, profile, ...metadata };
  }
  rmSync(active, { force: true });
  const log = join(profile, 'browser.log');
  const logFd = openSync(log, 'a');
  let child;
  try { child = await launch(profile, logFd, target.headless, env); }
  finally { closeSync(logFd); }
  let failure;
  child.once('error', error => { failure = error; });
  child.once('exit', code => { failure = new Error('Browser exited before readiness: ' + code); });
  child.unref();
  try {
    const deadline = Date.now() + readyMs;
    while (Date.now() < deadline) {
      if (failure) throw failure;
      const ready = readActivePort(active);
      if (ready) {
        const { port, path } = ready;
        const endpoint = 'http://127.0.0.1:' + port;
        let info;
        try { info = await waitForVersion(endpoint, path, version, delay, deadline); }
        catch (error) { throw new Error(error.message + '; own browser log: ' + log); }
        writeFileSync(file, JSON.stringify({ endpoint, ws: info.webSocketDebuggerUrl, profile, pid: child.pid, ...metadata }, null, 2));
        return { status: 'started', endpoint, profile, ...metadata, configure: 'browser_harness open uses this recorded endpoint by default; pass endpoint or set PI_BROWSER_HARNESS_CDP_URL only to override.' };
      }
      await delay(150);
    }
    throw new Error('Browser readiness timed out; own browser log: ' + log);
  } catch (error) {
    // external: Without a stored record, later stop and idle cleanup cannot find the launched browser.
    const outcome = await endLaunched(child, kill, confirmMs);
    throw new Error(`${error.message}; ${AFTER_FAILED_START[outcome](child.pid)}`, { cause: error });
  }
}
// external: A child process inherits every token in the Pi environment, and this one renders untrusted pages: it gets only what Chromium reads.
const BROWSER_ENV = /^(PATH|PATHEXT|HOME|TMPDIR|LANG|LANGUAGE|LC_\w+|TZ|LD_LIBRARY_PATH|DISPLAY|XAUTHORITY|WAYLAND_DISPLAY|XDG_\w+|DBUS_SESSION_BUS_ADDRESS|DESKTOP_SESSION|GNOME_\w+|KDE_\w+|\w+_PROXY|PI_BROWSER_HARNESS_\w+)$/i;
let starting;
/** The start of a browser_harness `open`: all sessions of this process that open at the same time wait for one start. */
export function startShared() {
  const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => BROWSER_ENV.test(name)));
  return starting ??= start(false, { env }).finally(() => { starting = undefined; });
}
export async function closeConnection(url, Constructor = WebSocket) {
  return new Promise((resolve, reject) => {
    const ws = new Constructor(url);
    let sent = false;
    const timer = setTimeout(() => { ws.close(); reject(new Error('Browser close unconfirmed; inspect before retry.')); }, 5000);
    const ended = () => {
      clearTimeout(timer);
      if (sent) resolve();
      else reject(new Error('CDP failed before close dispatch; browser was not asked to close.'));
    };
    ws.addEventListener('open', () => { ws.send(JSON.stringify({ id: 1, method: 'Browser.close' })); sent = true; });
    // external: Chromium may close the transport without a clean WebSocket handshake after Browser.close.

    ws.addEventListener('error', ended);
    ws.addEventListener('close', ended);
  });
}
export async function waitForClosed(endpoint, probe = version, wait = delay) {
  let lastError;
  for (let attempt = 0; attempt < 40; attempt++) {
    try { await probe(endpoint); }
    catch (error) {
      if (error.cause?.code === 'ECONNREFUSED') return;
      // external: ECONNRESET or timeout during shutdown does not prove the browser has closed.
      lastError = error;
    }
    await wait(100);
  }
  throw new Error('Browser closure not verified; outcome uncertain: ' + (lastError?.message ?? 'endpoint still responds'));
}
async function stop() {
  const { saved, current, gone } = await recordedBrowser(record);
  if (!saved) return { status: 'not_started', scope: home };
  if (gone) return { status: 'not_running', profileRetained: saved.profile };
  if (current.webSocketDebuggerUrl !== saved.ws) throw new Error('Browser identity mismatch; refused to close.');
  await closeConnection(saved.ws);
  // external: A closed WebSocket does not prove the CDP endpoint stopped serving.
  await waitForClosed(saved.endpoint);
  unlinkSync(record);
  return { status: 'closed', profileRetained: saved.profile };
}
export function touch(file = activity) {
  mkdirSync(join(file, '..'), { recursive: true });
  writeFileSync(file, String(Date.now()));
}
const mtime = file => { try { return statSync(file).mtimeMs; } catch { return 0; } };
/**
 * Closes the recorded browser once nothing used it for `idleMs`: the launch record's mtime counts as a use, so a
 * browser started and never driven gets the full window too. Only the browser whose identity matches the record is
 * closed, with the same verified closure as `stop`; `0` disables it.
 */
export async function closeIdle(file = record, used = activity, idleMs, io = {}) {
  const { now = Date.now(), probe = version, close = closeConnection, closed = waitForClosed } = io;
  if (!idleMs) return { status: 'disabled' };
  const { saved, current, gone } = await recordedBrowser(file, probe);
  if (!saved) return { status: 'not_started' };
  if (gone) return { status: 'not_running' };
  const idle = now - Math.max(mtime(file), mtime(used));
  if (idle < idleMs) return { status: 'in_use', idleMs: idle };
  if (current.webSocketDebuggerUrl !== saved.ws) return { status: 'refused', message: 'Browser identity mismatch; not closed.' };
  await close(saved.ws);
  await closed(saved.endpoint);
  unlinkSync(file);
  return { status: 'closed_idle', idleMinutes: Math.round(idle / 60000), profileRetained: saved.profile };
}

export async function status(file = record, probe = version) {
  const { saved, current, gone } = await recordedBrowser(file, probe);
  if (!saved) return { status: 'not_started' };
  if (gone) return { status: 'not_running', ...saved };
  if (current.webSocketDebuggerUrl !== saved.ws) throw new Error('Browser identity mismatch; inspect browser.json.');
  return { status: 'running', ...saved };
}

if (process.argv[1] && resolve(process.argv[1]).toLowerCase() === fileURLToPath(import.meta.url).toLowerCase()) {
const [action, flag] = process.argv.slice(2);
let stream = process.stdout, code = 0, answer;
try {
  if (!['start', 'stop', 'status'].includes(action) || (flag && !(action === 'start' && flag === '--headless')) || process.argv.length > 4) throw new Error('Usage: npm run browser -- start [--headless] | status | stop');
  answer = action === 'start' ? await start(flag === '--headless') : action === 'stop' ? await stop() : await status();
} catch (error) { stream = process.stderr; code = 1; answer = { status: 'error', message: error.message }; }
// external: An open WebSocket can keep Node alive after a command has answered.

stream.write(JSON.stringify(answer) + '\n', () => process.exit(code));
}
