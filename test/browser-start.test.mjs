import assert from 'node:assert/strict';
import { test } from 'node:test';
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { browserArgs, majorVersion, noDisplay, normalUserAgent, start } from '../scripts/browser.mjs';



const tree = fileURLToPath(new URL('./fixtures/process-tree.mjs', import.meta.url));
const running = pid => { try { process.kill(pid, 0); return true; } catch (error) { return error.code !== 'ESRCH'; } };

async function launchTree(dir) {
  const file = join(dir, 'pids');
  const root = spawn(process.execPath, [tree, file], { detached: true, stdio: 'ignore', windowsHide: true });
  for (let waited = 0; waited < 20_000; waited += 25) {
    const pids = existsSync(file) ? /^parent (\d+)\nchild (\d+)\n$/.exec(readFileSync(file, 'utf8')) : null;
    if (pids) return { root, parent: Number(pids[1]), child: Number(pids[2]) };
    await delay(25);
  }
  root.kill('SIGKILL');
  throw new Error('fixture tree did not start');
}

function reap(dir, ...pids) {
  for (const pid of pids.filter(pid => pid !== undefined)) {
    try { process.kill(pid, 'SIGKILL'); }
    catch (error) { if (error.code !== 'ESRCH') throw error; }
  }
  rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
}

test('a launch that becomes ready is recorded and left running', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  const ready = fileURLToPath(new URL('./fixtures/ready-browser.mjs', import.meta.url));
  let browser;
  try {
    const launch = profile => (browser = spawn(process.execPath, [ready, profile], { detached: true, stdio: 'ignore', windowsHide: true }));
    const result = await start(true, { dir, launch, kill: () => assert.fail('a browser that became ready is never ended') });
    const saved = JSON.parse(readFileSync(join(dir, 'browser.json'), 'utf8'));
    assert.equal(result.status, 'started');
    assert.deepEqual([saved.endpoint, saved.profile, saved.pid], [result.endpoint, result.profile, browser.pid]);
    assert.match(saved.ws, /^ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/stand-in$/);
    assert.equal(running(browser.pid), true);
  } finally { reap(dir, browser?.pid); }
});
test('a launch that never becomes ready ends the browser it started, children included, and leaves no record', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  let launched;
  try {
    const failure = await start(true, { dir, readyMs: 50, launch: async () => (launched = await launchTree(dir)).root }).catch(error => error);
    assert.ok(failure instanceof Error, 'a browser that never opens its debugging port is a failed start');
    assert.equal(running(launched.parent), false, 'the process start launched is gone');
    assert.equal(running(launched.child), false, 'and so is the child that process had started');
    assert.equal(existsSync(join(dir, 'browser.json')), false, 'a failed start records no browser');
    assert.match(failure.message, /^Browser readiness timed out; .*was closed; start can be run again\.$/);
    assert.ok(failure.message.includes(`(pid ${launched.parent})`), failure.message);
  } finally { reap(dir, launched?.parent, launched?.child); }
});
test('the fixture child outlives a parent-only kill, so only ending the whole tree passes the test above', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  let launched;
  try {
    launched = await launchTree(dir);
    process.kill(launched.parent, 'SIGKILL');
    for (let waited = 0; running(launched.parent) && waited < 5000; waited += 25) await delay(25);
    assert.equal(running(launched.parent), false);
    await delay(500);
    assert.equal(running(launched.child), true, 'only the parent was killed');
  } finally { reap(dir, launched?.parent, launched?.child); }
});
test('a failed start whose browser cannot be confirmed closed says so and names the pid, never that it was closed', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  let launched;
  try {
    // external: A successful kill call alone does not prove that the process stopped.

    const stuck = { dir, readyMs: 50, confirmMs: 100, launch: async () => (launched = await launchTree(dir)).root, kill: () => true };
    const failure = await start(true, stuck).catch(error => error);
    assert.ok(failure instanceof Error);
    assert.equal(running(launched.parent), true, 'the browser is in fact still running');
    assert.match(failure.message, /^Browser readiness timed out; .*could not be confirmed closed; inspect pid \d+ before starting again\.$/);
    assert.ok(failure.message.includes(`inspect pid ${launched.parent} `), failure.message);
    assert.equal(existsSync(join(dir, 'browser.json')), false);
  } finally { reap(dir, launched?.parent, launched?.child); }
});
test('a browser that ended by itself or never started is reported as that, and nothing is killed', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  const untouched = { dir, kill: () => assert.fail('there is no running process to end') };
  try {
    const quits = () => spawn(process.execPath, ['-e', 'process.exit(7)'], { detached: true, stdio: 'ignore', windowsHide: true });
    await assert.rejects(start(true, { ...untouched, launch: quits }), /Browser exited before readiness: 7; the browser process this start opened \(pid \d+\) had already exited\.$/);
    const missing = () => spawn(join(dir, 'no-such-browser'), [], { detached: true, stdio: 'ignore', windowsHide: true });
    await assert.rejects(start(true, { ...untouched, launch: missing }), /ENOENT; no browser process was started\.$/);
    assert.equal(existsSync(join(dir, 'browser.json')), false);
  } finally { reap(dir); }
});

test('a Linux host without a display starts headless instead of a browser that exits at once', () => {
  assert.equal(noDisplay('linux', {}), true);
  assert.equal(noDisplay('linux', { DISPLAY: ':0' }), false);
  assert.equal(noDisplay('linux', { WAYLAND_DISPLAY: 'wayland-0' }), false);
  assert.equal(noDisplay('win32', {}), false);
  assert.equal(noDisplay('darwin', {}), false);
});

test('GPU stays on for a headless run unless asked off, and a visible browser is never affected', () => {
  const gpuOff = { PI_BROWSER_HARNESS_DISABLE_GPU: '1' };
  assert.equal(browserArgs('/p', true, {}).includes('--disable-gpu'), false);
  assert.equal(browserArgs('/p', true, gpuOff).includes('--disable-gpu'), true);
  assert.equal(browserArgs('/p', false, gpuOff).includes('--disable-gpu'), false);
  assert.equal(browserArgs('/p', true, {}).at(-1), 'about:blank');
});

test('a proxy set in the environment routes the browser through it', () => {
  assert.ok(browserArgs('/p', true, { PI_BROWSER_HARNESS_PROXY: 'socks5://127.0.0.1:1080' }).includes('--proxy-server=socks5://127.0.0.1:1080'));
  assert.equal(browserArgs('/p', true, {}).some(arg => arg.startsWith('--proxy-server')), false);
});

test('the browser does not announce itself as automated, so sign-in pages accept it', () => {
  assert.ok(browserArgs('/p', false, {}).includes('--disable-blink-features=AutomationControlled'));
});

test('a headless browser presents the normal Chrome user agent of its own version, never HeadlessChrome', () => {
  const ua = browserArgs('/p', true, {}, '159').find(arg => arg.startsWith('--user-agent='));
  assert.match(ua, /Chrome\/159\.0\.0\.0 Safari/);
  assert.doesNotMatch(ua, /Headless/);
  assert.equal(browserArgs('/p', false, {}, '159').some(arg => arg.startsWith('--user-agent=')), false);
  assert.equal(browserArgs('/p', true, {}).some(arg => arg.startsWith('--user-agent=')), false);
  assert.equal(majorVersion('chrome', 'linux', () => ({ stdout: 'Google Chrome for Testing 159.0.8154.6 \n' })), '159');
  assert.equal(majorVersion('chrome', 'linux', () => ({ stdout: '' })), null);
  const neverRun = () => assert.fail('Windows browsers open a window on --version');
  assert.equal(majorVersion('C:\\x\\chrome-headless-shell\\win64-159.0.8154.6\\chrome-headless-shell-win64\\chrome-headless-shell.exe', 'win32', neverRun), '159');
  assert.equal(majorVersion('C:/Edge/Application/msedge.exe', 'win32', neverRun), null);
  assert.equal(majorVersion('\\\\10.0.0.12\\apps\\chrome.exe', 'win32', neverRun), null);
  assert.match(normalUserAgent('159', 'win32'), /Windows NT 10\.0/);
});

test('a version probe that ignores SIGTERM does not block the launch', { skip: process.platform === 'win32' }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'bh-version-'));
  const exe = join(dir, 'chrome');
  writeFileSync(exe, "#!/bin/sh\ntrap '' TERM\nexec sleep 30\n", { mode: 0o755 });
  try {
    const started = Date.now();
    assert.equal(majorVersion(exe, 'linux', undefined, 300), null);
    assert.ok(Date.now() - started < 5000);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('a fixed profile keeps its logins across starts and a stale debugging port file is never read', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-'));
  const profile = join(dir, 'kept');
  const ready = fileURLToPath(new URL('./fixtures/ready-browser.mjs', import.meta.url));
  let browser;
  try {
    mkdirSync(profile);
    writeFileSync(join(profile, 'Cookies'), 'login');
    writeFileSync(join(profile, 'DevToolsActivePort'), '1\n/devtools/browser/stale');
    const launch = p => (browser = spawn(process.execPath, [ready, p], { detached: true, stdio: 'ignore', windowsHide: true }));
    const result = await start(true, { dir, launch, env: { PI_BROWSER_HARNESS_PROFILE: profile } });
    assert.equal(result.profile, profile);
    assert.equal(readFileSync(join(profile, 'Cookies'), 'utf8'), 'login');
    assert.notEqual(result.endpoint, 'http://127.0.0.1:1');
  } finally { reap(dir, browser?.pid); }
});

test('two concurrent start calls wait on the startup lock and share one browser instance', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-lock-'));
  const ready = fileURLToPath(new URL('./fixtures/ready-browser.mjs', import.meta.url));
  let launches = 0;
  let browser;
  try {
    const launch = async profile => {
      launches++;
      await delay(150);
      return (browser = spawn(process.execPath, [ready, profile], { detached: true, stdio: 'ignore', windowsHide: true }));
    };
    const [first, second] = await Promise.all([
      start(true, { dir, launch }),
      start(true, { dir, launch }),
    ]);
    assert.equal(launches, 1, 'concurrent starts must launch only one isolated browser');
    assert.equal(first.endpoint, second.endpoint);
    assert.deepEqual([first.status, second.status].sort(), ['running', 'started']);
    assert.equal(existsSync(join(dir, 'browser.start.lock')), false, 'startup lock is released after start');
  } finally { reap(dir, browser?.pid); }
});

test('aborting start mid-readiness cleans up the unready browser process tree and releases the lock', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-start-abort-'));
  let launched;
  const abort = new AbortController();
  try {
    const launch = async () => {
      launched = await launchTree(dir);
      setTimeout(() => abort.abort(), 50);
      return launched.root;
    };
    const failure = await start(true, { dir, readyMs: 10_000, launch, signal: abort.signal }).catch(error => error);
    assert.ok(failure instanceof Error);
    assert.match(failure.message, /^Browser launch aborted; .*was closed; start can be run again\.$/);
    assert.equal(running(launched.parent), false);
    assert.equal(running(launched.child), false);
    assert.equal(existsSync(join(dir, 'browser.json')), false);
    assert.equal(existsSync(join(dir, 'browser.start.lock')), false);
  } finally { reap(dir, launched?.parent, launched?.child); }
});
