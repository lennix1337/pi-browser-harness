import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { browserHarnessExtension } from '../src/index.ts';
import { CLOSE_AFTER_MS, TabRecord } from '../src/tabs.ts';


const fixture = fileURLToPath(new URL('./fixtures/fake-bridge-worker.mjs', import.meta.url));

function alive(pid: number): boolean {
  try { process.kill(pid, 0); return true; } catch (error) { return (error as NodeJS.ErrnoException).code !== 'ESRCH'; }
}

function loadExtension(options: Parameters<typeof browserHarnessExtension>[0]) {
  const handlers = new Map<string, () => Promise<unknown>>();
  let tool: { execute: (...args: unknown[]) => Promise<{ isError: boolean }> } | undefined;
  browserHarnessExtension(options)({
    on: (event: string, handler: () => Promise<unknown>) => { handlers.set(event, handler); },
    registerTool: (definition: typeof tool) => { tool = definition; },
  } as never);
  assert.ok(tool, 'browser_harness tool must be registered');
  return { handlers, tool };
}

test('session_shutdown ends the session worker and waits until it exited', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-lifecycle-'));
  const log = join(dir, 'worker.log');
  process.env.FAKE_LOG = log;
  try {
    const used = join(dir, 'last-used');
    const { handlers, tool } = loadExtension({ bridge: { command: { python: process.execPath, args: [fixture], passEnv: ['FAKE_LOG'] }, closeGraceMs: 2000 },
      idle: { minutes: 0, activity: used, record: join(dir, 'browser.json') } });
    const ctx = { sessionManager: { getSessionId: () => 'session-1' } };
    await tool.execute('call-0', { action: 'status' }, undefined, undefined, ctx);
    assert.equal(existsSync(used), false, 'status is a read and does not keep the browser alive');
    const first = await tool.execute('call-1', { action: 'open', endpoint: 'http://127.0.0.1:9333' }, undefined, undefined, ctx);
    const second = await tool.execute('call-2', { action: 'open', endpoint: 'http://127.0.0.1:9333' }, undefined, undefined, ctx);
    assert.equal(first.isError, false);
    assert.equal(second.isError, false);
    assert.ok(Date.now() - statSync(used).mtimeMs < 60_000, 'a page action restarts the idle clock');

    const pids = readFileSync(log, 'utf8').split('\n').filter(line => line.startsWith('pid ')).map(line => Number(line.slice(4)));
    assert.equal(pids.length, 1, 'two actions of one session share one persistent worker');
    assert.equal(alive(pids[0]!), true, 'the worker runs while the session is open');

    const shutdown = handlers.get('session_shutdown');
    assert.ok(shutdown, 'session_shutdown must end the bridge');
    await shutdown();
    assert.equal(alive(pids[0]!), false, 'session_shutdown resolves only after the worker exited');
  } finally {
    delete process.env.FAKE_LOG;
    rmSync(dir, { recursive: true, force: true });
  }
});

test('a slow in-flight closeUnused sweep does not delay closeIdle from closing an idle browser', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-idle-decouple-'));
  const tabsDir = join(dir, 'tabs');
  const browserRecord = join(dir, 'browser.json');
  const used = join(dir, 'last-used');
  let markSweepStarted!: () => void;
  const sweepStarted = new Promise<void>(resolve => { markSweepStarted = resolve; });
  let releaseSlowTab!: () => void;
  const slowTabPending = new Promise<void>(resolve => { releaseSlowTab = resolve; });
  let slowTabAnswered = false;
  let browserCloseSent = false;

  const slowTabServer = createServer(async (_req, res) => {
    markSweepStarted();
    await slowTabPending;
    slowTabAnswered = true;
    res.writeHead(200);
    res.end('Target is closing');
  });
  await new Promise<void>(resolve => slowTabServer.listen(0, '127.0.0.1', resolve));
  const slowPort = (slowTabServer.address() as AddressInfo).port;

  const idleServer = createServer((req, res) => {
    if (req.url === '/json/version') {
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ webSocketDebuggerUrl: `ws://127.0.0.1:${idlePort}/devtools/browser/idle-test` }));
    }
    res.writeHead(404);
    res.end();
  });
  idleServer.on('upgrade', (req, socket) => {
    const key = req.headers['sec-websocket-key'];
    const accept = createHash('sha1').update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n'
      + 'Upgrade: websocket\r\n'
      + 'Connection: Upgrade\r\n'
      + `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    socket.once('data', () => {
      browserCloseSent = true;
      socket.destroy();
      idleServer.close();
      idleServer.closeAllConnections();
    });
  });
  await new Promise<void>(resolve => idleServer.listen(0, '127.0.0.1', resolve));
  const idlePort = (idleServer.address() as AddressInfo).port;

  let shutdown: (() => Promise<unknown>) | undefined;
  try {
    const staleTab = '1'.repeat(32);
    const records = new TabRecord(tabsDir);
    records.opened(staleTab, { endpoint: `http://127.0.0.1:${slowPort}` });
    const agedTab = Date.now() / 1000 - CLOSE_AFTER_MS / 1000 - 1;
    utimesSync(join(tabsDir, `${staleTab}.json`), agedTab, agedTab);

    writeFileSync(browserRecord, JSON.stringify({
      endpoint: `http://127.0.0.1:${idlePort}`,
      ws: `ws://127.0.0.1:${idlePort}/devtools/browser/idle-test`,
      profile: join(dir, 'profile'),
    }));
    writeFileSync(used, String(Date.now() - 120_000));
    const agedIdle = Date.now() / 1000 - 120;
    utimesSync(browserRecord, agedIdle, agedIdle);
    utimesSync(used, agedIdle, agedIdle);

    const { handlers } = loadExtension({
      idle: { minutes: 1, everyMs: 50, record: browserRecord, activity: used, tabs: tabsDir },
    });
    shutdown = handlers.get('session_shutdown');
    assert.ok(shutdown, 'session_shutdown must be registered');

    await sweepStarted;
    const deadline = Date.now() + 3000;
    while (existsSync(browserRecord) && Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 20));
    }
    assert.equal(browserCloseSent, true, 'closeIdle must send Browser.close while closeUnused is still pending');
    assert.equal(existsSync(browserRecord), false, 'closeIdle must remove browser.json without waiting for closeUnused');
    assert.equal(slowTabAnswered, false, 'closeUnused was still in flight when closeIdle finished');
  } finally {
    releaseSlowTab();
    if (shutdown) await shutdown();
    slowTabServer.close();
    slowTabServer.closeAllConnections();
    idleServer.close();
    idleServer.closeAllConnections();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('extension syncs adopted and self-closed child tabs into TabRecord', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-child-record-'));
  const tabsDir = join(dir, 'tabs');
  const script = join(dir, 'popup-worker.mjs');
  const parentId = 'A'.repeat(32);
  const childId = 'B'.repeat(32);
  writeFileSync(script, `
import { createInterface } from 'node:readline';
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', line => {
  const msg = JSON.parse(line);
  if (msg.control === 'hello') return process.stdout.write(JSON.stringify({ id: msg.id, control: 'ready' }) + '\\n');
  if (msg.control === 'ping') return process.stdout.write(JSON.stringify({ id: msg.id, ok: true, control: 'pong' }) + '\\n');
  if (msg.action === 'open') return process.stdout.write(JSON.stringify({ id: msg.id, ok: true, result: { target: '${parentId}', session: 's-parent' } }) + '\\n');
  if (msg.action === 'exec' && msg.code === 'spawn') {
    return process.stdout.write(JSON.stringify({
      id: msg.id,
      ok: true,
      result: {
        status: 'ok',
        output: 'spawned\\n',
        url: 'http://127.0.0.1:9333/parent',
        adoptedTabs: [{ target: '${childId}', session: 's-child', opener: '${parentId}', url: 'http://127.0.0.1:9333/child' }],
      },
    }) + '\\n');
  }
  if (msg.action === 'exec' && msg.code === 'close-self') {
    return process.stdout.write(JSON.stringify({
      id: msg.id,
      ok: true,
      result: {
        status: 'ok',
        output: 'closed\\n',
        url: 'http://127.0.0.1:9333/child',
        destroyedTabs: ['${childId}'],
      },
    }) + '\\n');
  }
  process.stdout.write(JSON.stringify({ id: msg.id, ok: true, result: { success: true } }) + '\\n');
});
`);
  let shutdown: (() => Promise<unknown>) | undefined;
  try {
    const { handlers, tool } = loadExtension({
      bridge: { command: { python: process.execPath, args: [script] }, closeGraceMs: 2000 },
      idle: { minutes: 0, activity: join(dir, 'last-used'), record: join(dir, 'browser.json'), tabs: tabsDir },
    });
    shutdown = handlers.get('session_shutdown');
    const ctx = { sessionManager: { getSessionId: () => 'child-record-session' } };

    const opened = await tool.execute('c1', { action: 'open', endpoint: 'http://127.0.0.1:9333' }, undefined, undefined, ctx);
    assert.equal(opened.isError, false);
    assert.equal(existsSync(join(tabsDir, `${parentId}.json`)), true);

    const spawned = await tool.execute('c2', { action: 'exec', tab: parentId, code: 'spawn' }, undefined, undefined, ctx);
    assert.equal(spawned.isError, false);
    const childFile = join(tabsDir, `${childId}.json`);
    assert.equal(existsSync(childFile), true, 'adopted child tab must be written to TabRecord');
    assert.deepEqual(JSON.parse(readFileSync(childFile, 'utf8')), {
      endpoint: 'http://127.0.0.1:9333',
      url: 'http://127.0.0.1:9333/child',
    });

    const selfClosed = await tool.execute('c3', { action: 'exec', tab: childId, code: 'close-self' }, undefined, undefined, ctx);
    assert.equal(selfClosed.isError, false);
    assert.equal(existsSync(childFile), false, 'destroyed child tab must be removed from TabRecord');
  } finally {
    if (shutdown) await shutdown();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('extension open fails preflight with status error and quoted setup command when configured runtime is missing', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-missing-runtime-'));
  let shutdown: (() => Promise<unknown>) | undefined;
  try {
    const { handlers, tool } = loadExtension({
      bridge: { command: { python: join(dir, '.venv', 'bin', 'python'), args: [] } },
      idle: { minutes: 0, activity: join(dir, 'last-used'), record: join(dir, 'browser.json'), tabs: join(dir, 'tabs') },
    });
    shutdown = handlers.get('session_shutdown');
    const ctx = { sessionManager: { getSessionId: () => 'missing-runtime-session' } };
    const result = await tool.execute('open-1', { action: 'open' }, undefined, undefined, ctx) as { isError: boolean; details: Record<string, unknown> };
    assert.equal(result.isError, true);
    assert.equal(result.details.status, 'error');
    assert.match(String(result.details.message), /Runtime missing\. Run cd ".*" && npm run setup/);
    assert.equal(existsSync(join(dir, 'browser.json')), false, 'no browser should be started when runtime preflight fails');
  } finally {
    if (shutdown) await shutdown();
    rmSync(dir, { recursive: true, force: true });
  }
});
