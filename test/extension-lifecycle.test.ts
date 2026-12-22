import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { browserHarnessExtension } from '../src/index.ts';


const fixture = fileURLToPath(new URL('./fixtures/fake-bridge-worker.mjs', import.meta.url));

function alive(pid: number): boolean {
  try { process.kill(pid, 0); return true; } catch (error) { return (error as NodeJS.ErrnoException).code !== 'ESRCH'; }
}

function loadExtension(options: Parameters<typeof browserHarnessExtension>[0]) {
  const handlers = new Map<string, () => Promise<unknown>>();
  let tool: { execute: (...args: unknown[]) => Promise<{ isError: boolean; details: Record<string, any> }> } | undefined;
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

test('idle timer closeIdle drops tabs for closed_idle and not_running endpoints across all active sessions', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-idle-notify-'));
  const recordFile = join(dir, 'browser.json');
  const usedFile = join(dir, 'last-used');
  const waitUntil = async (condition: () => boolean, timeoutMs = 3000) => {
    const deadline = Date.now() + timeoutMs;
    while (!condition()) {
      if (Date.now() > deadline) throw new Error('Timed out waiting for idle cleanup');
      await new Promise(resolve => setTimeout(resolve, 15));
    }
  };
  let mode: 'alive' | 'refused' = 'alive';
  const { handlers, tool } = loadExtension({
    bridge: { command: { python: process.execPath, args: [fixture] }, closeGraceMs: 2000 },
    idle: {
      minutes: 1,
      everyMs: 20,
      record: recordFile,
      activity: usedFile,
      io: {
        probe: async (origin: string) => {
          if (mode === 'refused') throw new Error('fetch failed', { cause: { code: 'ECONNREFUSED' } });
          return { webSocketDebuggerUrl: `ws://${origin.slice(7)}/browser/own` };
        },
        close: async () => {},
        closed: async () => {},
      },
    },
  });
  try {
    const s1 = { sessionManager: { getSessionId: () => 'session-1' } };
    const s2 = { sessionManager: { getSessionId: () => 'session-2' } };
    const s3 = { sessionManager: { getSessionId: () => 'session-3' } };
    assert.equal((await tool.execute('o1', { action: 'open', endpoint: 'http://127.0.0.1:9444' }, undefined, undefined, s1)).isError, false);
    assert.equal((await tool.execute('o2', { action: 'open', endpoint: 'http://127.0.0.1:9444' }, undefined, undefined, s2)).isError, false);
    assert.equal((await tool.execute('o3', { action: 'open', endpoint: 'http://127.0.0.1:9555' }, undefined, undefined, s3)).isError, false);

    const old = (Date.now() - 5 * 60_000) / 1000;
    writeFileSync(recordFile, JSON.stringify({ endpoint: 'http://127.0.0.1:9444', ws: 'ws://127.0.0.1:9444/browser/own', profile: 'p1' }));
    utimesSync(recordFile, old, old);
    utimesSync(usedFile, old, old);
    await waitUntil(() => !existsSync(recordFile));
    await new Promise(resolve => setTimeout(resolve, 30));

    assert.deepEqual((await tool.execute('st1', { action: 'status' }, undefined, undefined, s1)).details.tabs, []);
    assert.deepEqual((await tool.execute('st2', { action: 'status' }, undefined, undefined, s2)).details.tabs, []);
    assert.deepEqual((await tool.execute('st3', { action: 'status' }, undefined, undefined, s3)).details.tabs, ['fake-tab']);

    mode = 'refused';
    writeFileSync(recordFile, JSON.stringify({ endpoint: 'http://127.0.0.1:9555', ws: 'ws://127.0.0.1:9555/browser/own', profile: 'p2' }));
    await waitUntil(() => !existsSync(recordFile));
    await new Promise(resolve => setTimeout(resolve, 30));

    assert.deepEqual((await tool.execute('st4', { action: 'status' }, undefined, undefined, s3)).details.tabs, []);
  } finally {
    await handlers.get('session_shutdown')?.();
    rmSync(dir, { recursive: true, force: true });
  }
});
