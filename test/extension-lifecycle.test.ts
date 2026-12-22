import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync } from 'node:fs';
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

test('open lazily auto-launches and relaunches after closeIdle removes browser.json', async () => {
  const savedCdp = process.env.PI_BROWSER_HARNESS_CDP_URL;
  const savedAuto = process.env.PI_BROWSER_HARNESS_AUTO_LAUNCH;
  delete process.env.PI_BROWSER_HARNESS_CDP_URL;
  delete process.env.PI_BROWSER_HARNESS_AUTO_LAUNCH;
  const dir = mkdtempSync(join(tmpdir(), 'pi-browser-autolaunch-'));
  const log = join(dir, 'worker.log');
  const recordFile = join(dir, 'browser.json');
  process.env.FAKE_LOG = log;
  let launches = 0;
  try {
    const { handlers, tool } = loadExtension({
      bridge: { command: { python: process.execPath, args: [fixture], passEnv: ['FAKE_LOG'] }, closeGraceMs: 2000 },
      idle: { minutes: 0, activity: join(dir, 'last-used'), record: recordFile },
      launch: async () => {
        if (existsSync(recordFile)) return JSON.parse(readFileSync(recordFile, 'utf8')).endpoint;
        launches++;
        const endpoint = `http://127.0.0.1:${41300 + launches}`;
        const { writeFileSync } = await import('node:fs');
        writeFileSync(recordFile, JSON.stringify({ endpoint, ws: `ws://127.0.0.1:${41300 + launches}/devtools/browser/fake`, profile: dir, pid: process.pid }));
        return endpoint;
      },
    });
    const ctx = { sessionManager: { getSessionId: () => 'session-auto' } };
    const status = await tool.execute('call-status', { action: 'status' }, undefined, undefined, ctx);
    assert.equal(status.isError, false);
    assert.equal(launches, 0, 'status never launches');

    const first = await tool.execute('call-1', { action: 'open' }, undefined, undefined, ctx);
    assert.equal(first.isError, false);
    assert.equal(launches, 1, 'first open auto-launches isolated browser');

    const second = await tool.execute('call-2', { action: 'open' }, undefined, undefined, ctx);
    assert.equal(second.isError, false);
    assert.equal(launches, 1, 'second open reuses recorded browser');

    rmSync(recordFile, { force: true });
    const afterIdle = await tool.execute('call-3', { action: 'open' }, undefined, undefined, ctx);
    assert.equal(afterIdle.isError, false);
    assert.equal(launches, 2, 'open after closeIdle removed browser.json relaunches automatically');

    await handlers.get('session_shutdown')?.();
  } finally {
    if (savedCdp !== undefined) process.env.PI_BROWSER_HARNESS_CDP_URL = savedCdp;
    if (savedAuto !== undefined) process.env.PI_BROWSER_HARNESS_AUTO_LAUNCH = savedAuto;
    delete process.env.FAKE_LOG;
    rmSync(dir, { recursive: true, force: true });
  }
});
