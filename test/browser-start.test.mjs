import assert from 'node:assert/strict';
import { test } from 'node:test';
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { browserArgs, launchBrowser, majorVersion, noDisplay, normalUserAgent, start } from '../scripts/browser.mjs';

// external: A host may export its logged-in profile and proxy to every shell; start() would use them here.
delete process.env.PI_BROWSER_HARNESS_PROFILE;
delete process.env.PI_BROWSER_HARNESS_PROXY;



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

test('a fixed profile keeps its logins across starts, a stale debugging port file is never read, and a live browser without a record is reused', async () => {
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
    rmSync(join(dir, 'browser.json'));
    const again = await start(true, { dir, launch: () => assert.fail('the profile already has a browser'), env: { PI_BROWSER_HARNESS_PROFILE: profile } });
    assert.deepEqual(again, {
      status: 'running',
      endpoint: result.endpoint,
      profile,
      executable: result.executable,
      engine: result.engine,
      headless: true,
    });
    const adopted = JSON.parse(readFileSync(join(dir, 'browser.json'), 'utf8'));
    assert.equal(adopted.endpoint, result.endpoint, 'the browser is recorded again');
    assert.equal(adopted.executable, result.executable);
    assert.equal(adopted.engine, result.engine);
    assert.equal(adopted.headless, true);
  } finally { reap(dir, browser?.pid); }
});

test('launchBrowser hides console windows on Windows for Blood even without --headless and for headless Chromium', () => {
  const calls = [];
  const fakeSpawn = (exe, args, opts) => { calls.push({ exe, args, opts }); return { pid: 1 }; };
  const winIo = { available: p => ['c:\\tools\\blood-browser.exe', 'c:\\chrome\\chrome.exe'].includes(p.toLowerCase()), extra: [], headlessCache: '/nonexistent' };
  launchBrowser('C:\\profile', 3, false, { PI_BROWSER_HARNESS_EXECUTABLE: 'Blood-Browser', PATH: 'C:\\Tools', PATHEXT: '.EXE' }, fakeSpawn, 'win32', winIo);
  assert.equal(calls[0].exe, 'C:\\Tools\\Blood-Browser.EXE');
  assert.deepEqual(calls[0].args.slice(0, 3), ['serve', '--cdp', '--shared']);
  assert.equal(calls[0].opts.windowsHide, true);
  launchBrowser('C:\\profile', 3, false, { PI_BROWSER_HARNESS_EXECUTABLE: 'C:\\Chrome\\chrome.exe' }, fakeSpawn, 'win32', winIo);
  assert.equal(calls[1].exe, 'C:\\Chrome\\chrome.exe');
  assert.equal(calls[1].opts.windowsHide, false);
  launchBrowser('C:\\profile', 3, true, { PI_BROWSER_HARNESS_EXECUTABLE: 'C:\\Chrome\\chrome.exe' }, fakeSpawn, 'win32', winIo);
  assert.equal(calls[2].opts.windowsHide, true);
});

test('start persists launch metadata, reuses matching settings, and fails fast on executable, profile, or headless mismatch', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-mismatch-'));
  const binDir = join(dir, 'bin');
  const chromeExe = join(binDir, 'google-chrome');
  const bloodExe = join(binDir, 'blood-browser');
  const profileA = join(dir, 'profile-a');
  const profileB = join(dir, 'profile-b');
  mkdirSync(binDir, { recursive: true });
  writeFileSync(chromeExe, '');
  writeFileSync(bloodExe, '');
  const ready = fileURLToPath(new URL('./fixtures/ready-browser.mjs', import.meta.url));
  let browser;
  try {
    const launch = p => (browser = spawn(process.execPath, [ready, p], { detached: true, stdio: 'ignore', windowsHide: true }));
    const chromeEnv = { DISPLAY: ':0', PATH: binDir, PI_BROWSER_HARNESS_EXECUTABLE: chromeExe, PI_BROWSER_HARNESS_PROFILE: profileA };
    const started = await start(false, { dir, launch, env: chromeEnv, platform: 'linux' });
    assert.equal(started.status, 'started');
    assert.equal(started.executable, chromeExe);
    assert.equal(started.engine, 'chromium');
    assert.equal(started.headless, false);
    const savedBefore = readFileSync(join(dir, 'browser.json'), 'utf8');
    const savedJson = JSON.parse(savedBefore);
    assert.equal(savedJson.executable, chromeExe);
    assert.equal(savedJson.engine, 'chromium');
    assert.equal(savedJson.headless, false);

    const reused = await start(false, { dir, launch: () => assert.fail('matching start must reuse'), env: chromeEnv, platform: 'linux' });
    assert.deepEqual(reused, {
      status: 'running',
      endpoint: started.endpoint,
      profile: profileA,
      executable: chromeExe,
      engine: 'chromium',
      headless: false,
    });

    const bloodEnv = { DISPLAY: ':0', PATH: binDir, PI_BROWSER_HARNESS_EXECUTABLE: 'blood-browser', PI_BROWSER_HARNESS_PROFILE: profileB };
    const bloodErr = await start(false, { dir, launch: () => assert.fail('mismatch must not launch'), env: bloodEnv, platform: 'linux' }).catch(e => e);
    assert.ok(bloodErr instanceof Error);
    assert.match(bloodErr.message, /mismatch/i);
    assert.match(bloodErr.message, /engine=chromium/);
    assert.match(bloodErr.message, /engine=blood/);
    assert.ok(bloodErr.message.includes(profileA));
    assert.ok(bloodErr.message.includes(profileB));
    assert.match(bloodErr.message, /npm run browser -- stop/);
    assert.match(bloodErr.message, /PI_BROWSER_HARNESS_HOME/);

    const profileErr = await start(false, { dir, launch: () => assert.fail('profile mismatch must not launch'), env: { ...chromeEnv, PI_BROWSER_HARNESS_PROFILE: profileB }, platform: 'linux' }).catch(e => e);
    assert.ok(profileErr instanceof Error);
    assert.match(profileErr.message, /profile/);

    const headlessErr = await start(true, { dir, launch: () => assert.fail('headless mismatch must not launch'), env: chromeEnv, platform: 'linux' }).catch(e => e);
    assert.ok(headlessErr instanceof Error);
    assert.match(headlessErr.message, /headless/);

    assert.equal(readFileSync(join(dir, 'browser.json'), 'utf8'), savedBefore, 'mismatches leave browser.json intact');
    assert.equal(running(browser.pid), true, 'mismatches leave the running browser intact');
  } finally { reap(dir, browser?.pid); }
});

test('start handles legacy browser.json records without crashing and refuses silent reuse on explicit executable or profile mismatch', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-legacy-'));
  const binDir = join(dir, 'bin');
  const bloodExe = join(binDir, 'blood-browser');
  const profileA = join(dir, 'profile-a');
  const profileB = join(dir, 'profile-b');
  mkdirSync(binDir, { recursive: true });
  mkdirSync(profileA, { recursive: true });
  writeFileSync(bloodExe, '');
  const ready = fileURLToPath(new URL('./fixtures/ready-browser.mjs', import.meta.url));
  let browser;
  try {
    const launch = p => (browser = spawn(process.execPath, [ready, p], { detached: true, stdio: 'ignore', windowsHide: true }));
    const started = await start(true, { dir, launch, env: { PI_BROWSER_HARNESS_PROFILE: profileA } });
    const fullRecord = JSON.parse(readFileSync(join(dir, 'browser.json'), 'utf8'));
    const legacy = { endpoint: fullRecord.endpoint, ws: fullRecord.ws, profile: fullRecord.profile, pid: fullRecord.pid };
    writeFileSync(join(dir, 'browser.json'), JSON.stringify(legacy));

    const reused = await start(true, { dir, launch: () => assert.fail('legacy default reuse must not launch'), env: {} });
    assert.deepEqual(reused, { status: 'running', endpoint: started.endpoint, profile: profileA });

    await assert.rejects(
      start(false, { dir, launch: () => assert.fail('explicit executable against legacy record must fail'), env: { PATH: binDir, PI_BROWSER_HARNESS_EXECUTABLE: 'blood-browser' } }),
      /Browser launch mismatch.*executable.*npm run browser -- stop.*PI_BROWSER_HARNESS_HOME/,
    );
    await assert.rejects(
      start(true, { dir, launch: () => assert.fail('explicit profile mismatch against legacy record must fail'), env: { PI_BROWSER_HARNESS_PROFILE: profileB } }),
      /Browser launch mismatch.*profile.*npm run browser -- stop.*PI_BROWSER_HARNESS_HOME/,
    );
    assert.equal(running(browser.pid), true);
  } finally { reap(dir, browser?.pid); }
});
