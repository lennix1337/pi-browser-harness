import assert from 'node:assert/strict';
import { test } from 'node:test';
import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseCliArgs } from '../scripts/browser.mjs';


const cli = fileURLToPath(new URL('../scripts/browser.mjs', import.meta.url));
const env = home => ({ ...process.env, PI_BROWSER_HARNESS_HOME: home });


async function silentBrowser() {
  const sockets = new Set();
  const seen = { frames: 0 };
  const server = createServer((_request, response) => {
    response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify({ webSocketDebuggerUrl: `ws://127.0.0.1:${server.address().port}/devtools/browser/silent` }));
  });
  server.on('connection', socket => { sockets.add(socket); socket.on('close', () => sockets.delete(socket)); });
  server.on('upgrade', (request, socket) => {
    const accept = createHash('sha1').update(request.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    socket.on('data', () => { seen.frames++; });
    socket.on('error', () => {  });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return { endpoint: `http://127.0.0.1:${port}`, ws: `ws://127.0.0.1:${port}/devtools/browser/silent`, seen,
    close() { for (const socket of sockets) socket.destroy(); server.close(); } };
}

test('stop answers and ends even when the browser never drops its connection', async () => {
  const browser = await silentBrowser();
  const home = mkdtempSync(join(tmpdir(), 'browser-cli-'));
  writeFileSync(join(home, 'browser.json'), JSON.stringify({ endpoint: browser.endpoint, ws: browser.ws, profile: join(home, 'profile-silent') }));
  const command = spawn(process.execPath, [cli, 'stop'], { env: env(home), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
  let out = '', err = '', capped = false;
  command.stdout.on('data', chunk => { out += chunk; });
  command.stderr.on('data', chunk => { err += chunk; });
  // external: An open socket can keep a Node command alive after its answer.

  const cap = setTimeout(() => { capped = true; command.kill('SIGKILL'); }, 20_000);
  try {
    const [code] = await once(command, 'close');
    assert.equal(capped, false, `the command had answered (${err.trim()}) and was still running after 20 s`);
    assert.equal(code, 1);
    assert.deepEqual(JSON.parse(err), { status: 'error', message: 'Browser close unconfirmed; inspect before retry.' });
    assert.equal(out, '');
    assert.ok(browser.seen.frames >= 1, 'Browser.close reached the browser');
    assert.ok(existsSync(join(home, 'browser.json')), 'an unconfirmed close keeps the record');
  } finally {
    clearTimeout(cap);
    command.kill('SIGKILL');
    browser.close();
    rmSync(home, { recursive: true, force: true, maxRetries: 5 });
  }
});

async function runCli(home, ...args) {
  const command = spawn(process.execPath, [cli, ...args], { env: env(home), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
  let stdout = '', stderr = '';
  command.stdout.on('data', chunk => { stdout += chunk; });
  command.stderr.on('data', chunk => { stderr += chunk; });
  const [status] = await once(command, 'close');
  return { status, stdout, stderr };
}

test('the command prints one JSON line, probes status live, cleans stale records, and exits accordingly', async () => {
  const home = mkdtempSync(join(tmpdir(), 'browser-cli-'));
  const recordFile = join(home, 'browser.json');
  const browser = await silentBrowser();
  try {
    const none = await runCli(home, 'status');
    assert.deepEqual([none.status, JSON.parse(none.stdout), none.stderr], [0, { status: 'not_started' }, '']);
    const saved = { endpoint: browser.endpoint, ws: browser.ws, profile: 'p', pid: 1 };
    writeFileSync(recordFile, JSON.stringify(saved));
    const running = await runCli(home, 'status');
    assert.deepEqual([running.status, JSON.parse(running.stdout), running.stderr], [0, { status: 'running', ...saved }, '']);
    assert.ok(running.stdout.endsWith('}\n'), 'the whole line reached the pipe before the exit');
    assert.equal(existsSync(recordFile), true, 'a live browser keeps its record');
    const wrong = { ...saved, ws: saved.ws + '-other' };
    writeFileSync(recordFile, JSON.stringify(wrong));
    const mismatch = await runCli(home, 'status');
    assert.equal(mismatch.status, 1);
    assert.equal(mismatch.stdout, '');
    assert.match(JSON.parse(mismatch.stderr).message, /identity mismatch/i);
    assert.equal(existsSync(recordFile), true, 'an identity mismatch keeps the record');
    writeFileSync(recordFile, JSON.stringify(saved));
    browser.close();
    const stopped = await runCli(home, 'status');
    assert.deepEqual([stopped.status, JSON.parse(stopped.stdout), stopped.stderr], [0, { status: 'not_running', ...saved }, '']);
    assert.equal(existsSync(recordFile), false, 'a closed port removes the stale record');
    const usage = await runCli(home, 'restart');
    assert.equal(usage.status, 1);
    assert.equal(usage.stdout, '');
    assert.match(JSON.parse(usage.stderr).message, /^Usage: npm run browser -- start \[--headless\] \[--ignore-https-errors\] \| status \| stop$/);
  } finally {
    browser.close();
    rmSync(home, { recursive: true, force: true, maxRetries: 5 });
  }
});

test('CLI parser accepts --ignore-https-errors alone or with --headless and rejects unknown, duplicate, or misplaced flags', async () => {
  assert.deepEqual(parseCliArgs(['start']), { action: 'start', headless: false, ignoreHttpsErrors: false });
  assert.deepEqual(parseCliArgs(['start', '--headless']), { action: 'start', headless: true, ignoreHttpsErrors: false });
  assert.deepEqual(parseCliArgs(['start', '--ignore-https-errors']), { action: 'start', headless: false, ignoreHttpsErrors: true });
  assert.deepEqual(parseCliArgs(['start', '--headless', '--ignore-https-errors']), { action: 'start', headless: true, ignoreHttpsErrors: true });
  assert.deepEqual(parseCliArgs(['start', '--ignore-https-errors', '--headless']), { action: 'start', headless: true, ignoreHttpsErrors: true });
  assert.deepEqual(parseCliArgs(['status']), { action: 'status', headless: false, ignoreHttpsErrors: false });
  assert.deepEqual(parseCliArgs(['stop']), { action: 'stop', headless: false, ignoreHttpsErrors: false });

  for (const bad of [
    ['start', '--unknown'],
    ['start', '--headless', '--unknown'],
    ['start', '--headless', '--headless'],
    ['start', '--ignore-https-errors', '--ignore-https-errors'],
    ['status', '--ignore-https-errors'],
    ['stop', '--headless'],
  ]) {
    assert.throws(() => parseCliArgs(bad), /^Error: Usage: npm run browser -- start \[--headless\] \[--ignore-https-errors\] \| status \| stop$/);
  }

  const home = mkdtempSync(join(tmpdir(), 'browser-cli-flags-'));
  try {
    const unknown = await runCli(home, 'start', '--ignore-https-errors', '--bogus');
    assert.equal(unknown.status, 1);
    assert.equal(unknown.stdout, '');
    assert.match(JSON.parse(unknown.stderr).message, /^Usage: npm run browser -- start \[--headless\] \[--ignore-https-errors\] \| status \| stop$/);
  } finally {
    rmSync(home, { recursive: true, force: true, maxRetries: 5 });
  }
});
