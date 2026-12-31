import assert from 'node:assert/strict';
import { test } from 'node:test';
import { existsSync, mkdirSync, mkdtempSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { closeConnection, waitForVersion, waitForClosed, executable, playwrightChromium, headlessExecutable, recordedBrowser, closeIdle, touch, readActivePort, status, isBlood, browserEngine } from '../scripts/browser.mjs';

test('a locked or half-written DevToolsActivePort means not ready yet; other read errors still fail', () => {
  const failing = code => () => { throw Object.assign(new Error(code), { code }); };
  assert.equal(readActivePort('x', failing('EBUSY')), null);
  assert.equal(readActivePort('x', failing('ENOENT')), null);
  assert.equal(readActivePort('x', () => '9222\n'), null);
  assert.equal(readActivePort('x', () => ''), null);
  assert.deepEqual(readActivePort('x', () => '9222\r\n/devtools/browser/abc\n'), { port: '9222', path: '/devtools/browser/abc' });
  assert.throws(() => readActivePort('x', failing('EISDIR')), /EISDIR/);
});
test('explicit browser choice is respected; a missing executable never silently falls back', () => {
  assert.equal(executable('explicit-chrome', path => path === 'explicit-chrome'), 'explicit-chrome');
  assert.throws(() => executable('missing-chrome', () => false), /Configured browser executable does not exist/);
});
// external: Windows can retain hidden Chrome headless windows after exit; chrome-headless-shell avoids them.

test('headless start prefers chrome-headless-shell: explicit, then the newest cached build, else none', () => {
  const cache = join(mkdtempSync(join(tmpdir(), 'hs-')), 'headless-shell');
  assert.equal(headlessExecutable(undefined, cache), null);
  assert.equal(headlessExecutable('shell.exe', cache, p => p === 'shell.exe'), 'shell.exe');
  assert.throws(() => headlessExecutable('missing.exe', cache, () => false), /Configured headless browser executable does not exist/);
  const exe = process.platform === 'win32' ? 'chrome-headless-shell.exe' : 'chrome-headless-shell';
  mkdirSync(join(cache, 'chrome-headless-shell'), { recursive: true });
  writeFileSync(join(cache, 'chrome-headless-shell', '.metadata'), '{}');
  assert.equal(headlessExecutable(undefined, cache), null);
  for (const v of ['9.0.1', '157.0.8103.78', '24.0.5']) {
    const dir = join(cache, 'chrome-headless-shell', `os-${v}`, 'chrome-headless-shell-os');
    mkdirSync(dir, { recursive: true }); writeFileSync(join(dir, exe), '');
  }
  assert.equal(headlessExecutable(undefined, cache), join(cache, 'chrome-headless-shell', 'os-157.0.8103.78', 'chrome-headless-shell-os', exe));
});
test('shutdown reset is not closure; only independent connection refusal confirms it', async () => {
  let probes = 0;
  await waitForClosed('http://127.0.0.1:1', async () => {
    probes++; throw new Error('fetch failed', { cause: { code: probes === 1 ? 'ECONNRESET' : 'ECONNREFUSED' } });
  }, async () => {});
  assert.equal(probes, 2);
  await assert.rejects(waitForClosed('http://127.0.0.1:1', async () => { throw new Error('unclassified'); }, async () => {}), /closure not verified/);
  await assert.rejects(waitForClosed('http://127.0.0.1:1', async () => ({still:'serving'}), async () => {}), /closure not verified/);
});
test('DevTools file can precede endpoint readiness; retry only the read probe, never browser launch', async () => {
  let probes = 0;
  const result = await waitForVersion('http://127.0.0.1:1', '/browser/identity', async () => {
    if (++probes === 1) throw new Error('version endpoint not ready');
    return { webSocketDebuggerUrl: 'ws://127.0.0.1:1/browser/identity' };
  }, async () => {});
  assert.equal(probes, 2);
  assert.equal(result.webSocketDebuggerUrl, 'ws://127.0.0.1:1/browser/identity');
});
test('a different browser identity is refused, never retried', async () => {
  let probes = 0;
  await assert.rejects(waitForVersion('http://127.0.0.1:1', '/browser/owned', async () => {
    probes++; return { webSocketDebuggerUrl: 'ws://127.0.0.1:1/browser/other' };
  }, async () => {}), /identity mismatch/);
  assert.equal(probes, 1);
});
test('post-dispatch abnormal WS close proceeds to independent endpoint verification, without resend', async () => {
  let sends = 0;
  class ClosingBrowser extends EventTarget {
    constructor() { super(); queueMicrotask(() => this.dispatchEvent(new Event('open'))); }
    send(message) { assert.deepEqual(JSON.parse(message), {id:1,method:'Browser.close'}); sends++; queueMicrotask(() => this.dispatchEvent(new Event('error'))); }
    close() {}
  }
  await closeConnection('ws://127.0.0.1:1/test', ClosingBrowser);
  assert.equal(sends, 1);
});
test('pre-dispatch connection failure cannot be classified as a successful close', async () => {
  class FailedBrowser extends EventTarget {
    constructor() { super(); queueMicrotask(() => this.dispatchEvent(new Event('error'))); }
    close() {}
  }
  await assert.rejects(closeConnection('ws://127.0.0.1:1/test', FailedBrowser), /before close dispatch/);
});
test('a record whose endpoint refuses connections is stale and removed; other probe failures keep it', async () => {
  const file = join(mkdtempSync(join(tmpdir(), 'browser-record-')), 'browser.json');
  const saved = { endpoint: 'http://127.0.0.1:1', ws: 'ws://127.0.0.1:1/browser/x', profile: 'p' };
  assert.deepEqual(await recordedBrowser(file, async () => assert.fail('no record, nothing to probe')), {});
  writeFileSync(file, JSON.stringify(saved));
  const alive = await recordedBrowser(file, async () => ({ webSocketDebuggerUrl: saved.ws }));
  assert.deepEqual(alive, { saved, current: { webSocketDebuggerUrl: saved.ws } });
  assert.ok(existsSync(file), 'a live browser keeps its record');
  await assert.rejects(recordedBrowser(file, async () => { throw new Error('fetch failed', { cause: { code: 'ECONNRESET' } }); }), /fetch failed/);
  assert.ok(existsSync(file), 'a reset or timeout is not proof the browser is gone');
  const stale = await recordedBrowser(file, async () => { throw new Error('fetch failed', { cause: { code: 'ECONNREFUSED' } }); });
  assert.deepEqual(stale, { saved, gone: true });
  assert.equal(existsSync(file), false, 'the stale record is removed so start and stop are not blocked forever');
});

test('an idle recorded browser is closed after the idle window; recent use, another identity or zero keep it', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-idle-'));
  const file = join(dir, 'browser.json'), activity = join(dir, 'last-used');
  const saved = { endpoint: 'http://127.0.0.1:1', ws: 'ws://127.0.0.1:1/browser/own', profile: 'p' };
  const minute = 60_000, now = Date.now();
  let closes = 0;
  const io = { now, probe: async () => ({ webSocketDebuggerUrl: saved.ws }), close: async ws => { assert.equal(ws, saved.ws); closes++; }, closed: async () => {} };
  assert.equal((await closeIdle(file, activity, 30 * minute, io)).status, 'not_started');
  writeFileSync(file, JSON.stringify(saved));
  const old = (now - 40 * minute) / 1000;
  utimesSync(file, old, old);
  touch(activity);
  assert.equal((await closeIdle(file, activity, 30 * minute, io)).status, 'in_use', 'a recent action keeps the browser');
  utimesSync(activity, old, old);
  assert.equal((await closeIdle(file, activity, 0, io)).status, 'disabled');
  const other = await closeIdle(file, activity, 30 * minute, { ...io, probe: async () => ({ webSocketDebuggerUrl: 'ws://127.0.0.1:1/browser/other' }) });
  assert.equal(other.status, 'refused', 'a browser with another identity at that port is never closed');
  assert.equal(closes, 0);
  const result = await closeIdle(file, activity, 30 * minute, io);
  assert.equal(result.status, 'closed_idle');
  assert.equal(closes, 1);
  assert.equal(existsSync(file), false, 'the record goes with the closed browser');
});
test('a browser started but never used counts its idle time from the launch record', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-idle-'));
  const file = join(dir, 'browser.json');
  writeFileSync(file, JSON.stringify({ endpoint: 'http://127.0.0.1:1', ws: 'ws://x/own', profile: 'p' }));
  const io = { now: Date.now(), probe: async () => ({ webSocketDebuggerUrl: 'ws://x/own' }), close: async () => assert.fail('fresh launch must stay'), closed: async () => {} };
  assert.equal((await closeIdle(file, join(dir, 'absent'), 30 * 60_000, io)).status, 'in_use');
});

test('status probes the recorded browser, deletes stale records on ECONNREFUSED, and rejects mismatches or unclassified errors without deleting', async () => {
  const file = join(mkdtempSync(join(tmpdir(), 'browser-status-')), 'browser.json');
  const saved = { endpoint: 'http://127.0.0.1:1', ws: 'ws://127.0.0.1:1/browser/x', profile: 'p', pid: 1 };
  assert.deepEqual(await status(file, async () => assert.fail('no record, nothing to probe')), { status: 'not_started' });
  writeFileSync(file, JSON.stringify(saved));
  assert.deepEqual(await status(file, async () => ({ webSocketDebuggerUrl: saved.ws })), { status: 'running', ...saved });
  assert.equal(existsSync(file), true);
  await assert.rejects(status(file, async () => ({ webSocketDebuggerUrl: 'ws://127.0.0.1:1/browser/other' })), /identity mismatch/i);
  assert.equal(existsSync(file), true);
  await assert.rejects(status(file, async () => { throw new Error('fetch failed', { cause: { code: 'ECONNRESET' } }); }), /fetch failed/);
  assert.equal(existsSync(file), true);
  assert.deepEqual(await status(file, async () => { throw new Error('fetch failed', { cause: { code: 'ECONNREFUSED' } }); }), { status: 'not_running', ...saved });
  assert.equal(existsSync(file), false);
});

test('a Playwright chromium build is the last fallback, newest build first', () => {
  const builds = playwrightChromium('/pw', () => ['chromium-1194', 'chromium-1255', 'ffmpeg-1011']);
  assert.deepEqual(builds.slice(0, 2), [join('/pw', 'chromium-1255', 'chrome-linux-arm64', 'chrome'), join('/pw', 'chromium-1255', 'chrome-linux', 'chrome')]);
  const oldBuild = join('/pw', 'chromium-1194', 'chrome-linux', 'chrome');
  assert.equal(executable('', path => path === oldBuild, builds), oldBuild);
  assert.deepEqual(playwrightChromium('/none', () => { throw new Error('ENOENT'); }), []);
});

test('bare executable names resolve via PATH and PATHEXT and throw only when missing everywhere', () => {
  const binDir = mkdtempSync(join(tmpdir(), 'bh-path-'));
  const bloodPath = join(binDir, 'blood-browser');
  const shellPath = join(binDir, 'chrome-headless-shell');
  writeFileSync(bloodPath, '');
  writeFileSync(shellPath, '');
  mkdirSync(join(binDir, 'dir-not-exe'));
  assert.equal(executable('blood-browser', undefined, [], { PATH: binDir }), bloodPath);
  assert.equal(headlessExecutable('chrome-headless-shell', binDir, undefined, { PATH: binDir }), shellPath);
  assert.throws(() => executable('dir-not-exe', undefined, [], { PATH: binDir }), /Configured browser executable does not exist: dir-not-exe/);
  assert.throws(() => executable('missing-blood', undefined, [], { PATH: binDir }), /Configured browser executable does not exist: missing-blood/);
  assert.throws(() => headlessExecutable('missing-shell', binDir, undefined, { PATH: binDir }), /Configured headless browser executable does not exist: missing-shell/);
  const posixEnv = { PATH: '/empty:/opt/bin' };
  const posixAvailable = p => p === '/opt/bin/blood-browser' || p === '/opt/bin/chrome-headless-shell';
  assert.equal(executable('blood-browser', posixAvailable, [], posixEnv, 'linux'), '/opt/bin/blood-browser');
  assert.equal(headlessExecutable('chrome-headless-shell', binDir, posixAvailable, posixEnv, 'linux'), '/opt/bin/chrome-headless-shell');
  const winEnv = { Path: '"C:\\Empty";C:\\Tools', PATHEXT: '.COM;.EXE;.BAT' };
  const winAvailable = p => p === 'C:\\Tools\\blood-browser.EXE' || p === 'C:\\Tools\\Blood-Browser.exe' || p === 'C:\\Tools\\chrome-headless-shell.exe';
  assert.equal(executable('blood-browser', winAvailable, [], winEnv, 'win32'), 'C:\\Tools\\blood-browser.EXE');
  assert.equal(executable('Blood-Browser.exe', winAvailable, [], winEnv, 'win32'), 'C:\\Tools\\Blood-Browser.exe');
  assert.equal(headlessExecutable('chrome-headless-shell', binDir, winAvailable, winEnv, 'win32'), 'C:\\Tools\\chrome-headless-shell.exe');
  assert.throws(() => executable('C:\\Tools\\missing-browser', () => false, [], winEnv, 'win32'), /Configured browser executable does not exist/);
});

test('isBlood detects blood-browser case-insensitively across bare names and paths and browserEngine classifies engines', () => {
  assert.equal(isBlood('blood-browser'), true);
  assert.equal(isBlood('Blood-Browser'), true);
  assert.equal(isBlood('/usr/local/bin/blood-browser'), true);
  assert.equal(isBlood('C:\\Tools\\Blood-Browser.EXE'), true);
  assert.equal(isBlood('/usr/bin/google-chrome'), false);
  assert.equal(isBlood('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'), false);
  assert.equal(isBlood(''), false);
  assert.equal(browserEngine('/usr/local/bin/blood-browser'), 'blood');
  assert.equal(browserEngine('C:\\Tools\\Blood-Browser.EXE'), 'blood');
  assert.equal(browserEngine('/cache/chrome-headless-shell/linux-130/chrome-headless-shell'), 'chrome-headless-shell');
  assert.equal(browserEngine('C:\\cache\\chrome-headless-shell.EXE'), 'chrome-headless-shell');
  assert.equal(browserEngine('/usr/bin/google-chrome'), 'chromium');
});

test('status reports persisted executable, engine, and headless metadata alongside endpoint fields', async () => {
  const file = join(mkdtempSync(join(tmpdir(), 'browser-status-meta-')), 'browser.json');
  const saved = {
    endpoint: 'http://127.0.0.1:9222',
    ws: 'ws://127.0.0.1:9222/devtools/browser/meta',
    profile: '/tmp/blood-profile',
    pid: 42,
    executable: '/usr/local/bin/blood-browser',
    engine: 'blood',
    headless: true,
  };
  writeFileSync(file, JSON.stringify(saved));
  assert.deepEqual(await status(file, async () => ({ webSocketDebuggerUrl: saved.ws })), { status: 'running', ...saved });
});
