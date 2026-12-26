import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, rmSync, statSync, utimesSync } from 'node:fs';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { CLOSE_AFTER_MS, TabRecord } from '../src/tabs.ts';
import { tunnel } from '../src/tunnel.ts';

const [OLD, RECENT, FAR, LEFT, TAKEN, ORPHAN] = ['A', 'B', 'C', 'D', 'E', 'F'].map(letter => letter.repeat(32)) as [string, string, string, string, string, string];
const tabId = (index: number) => index.toString(16).toUpperCase().padStart(32, '0');

test('only recorded tabs without use for a day are closed; on another PC, not one a person went on with', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-'));
  const closed: string[] = [];
  const server = createServer((request, response) => {
    if (request.url === '/json/list') return response.end(JSON.stringify([{ id: LEFT, url: 'https://example.com/' }, { id: TAKEN, url: 'https://example.com/inbox' }]));
    closed.push(request.url!.replace('/json/close/', ''));
    response.end('Target is closing');
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`, url = 'https://example.com/';
  const file = (tab: string) => join(dir, `${tab}.json`), aged = Date.now() / 1000 - CLOSE_AFTER_MS / 1000 - 1;
  try {
    const record = new TabRecord(dir, async host => { if (host === 'off') throw new Error('that PC is off'); return endpoint; });
    for (const tab of [OLD, RECENT]) record.opened(tab, { endpoint });
    record.opened(FAR, { endpoint, host: 'off', url });
    for (const tab of [LEFT, TAKEN]) record.opened(tab, { endpoint, host: 'desk', url });
    for (const tab of [OLD, FAR, LEFT, TAKEN]) utimesSync(file(tab), aged, aged);
    assert.deepEqual((await record.closeUnused()).sort(), [OLD, LEFT]);
    assert.deepEqual(closed.sort(), [OLD, LEFT]);
    assert.deepEqual([OLD, RECENT, FAR, LEFT, TAKEN].filter(tab => existsSync(file(tab))), [RECENT, FAR, TAKEN]);
    const ended = createServer();
    await new Promise<void>(resolve => ended.listen(0, '127.0.0.1', resolve));
    const { port } = ended.address() as AddressInfo;
    await new Promise(resolve => ended.close(resolve));
    record.opened(ORPHAN, { endpoint: `http://127.0.0.1:${port}` });
    utimesSync(file(ORPHAN), aged, aged);
    assert.deepEqual(await record.closeUnused(), [ORPHAN], 'the tabs of a browser that ended are gone with it');
  } finally {
    server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('a host that is not a plain ssh name never reaches ssh', async () => {
  for (const host of ['-oProxyCommand=calc', '', 'a b', 'pc;reboot', '../pc']) {
    await assert.rejects(tunnel(host, { alive: async () => false, open: async () => false, run: async () => assert.fail('ssh ran') }), /ssh name/, host);
  }
});

test('multiple stale tabs on one reachable remote host reuse one tunnel check and one /json/list fetch', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-batch-'));
  const tabs = Array.from({ length: 8 }, (_, index) => tabId(index + 1));
  const preserved = tabs[2]!;
  const expectedClosed = tabs.filter(tab => tab !== preserved);
  const url = 'https://example.com/start';
  let linkCalls = 0;
  let listCalls = 0;
  const closed: string[] = [];
  const server = createServer((request, response) => {
    if (request.url === '/json/list') {
      listCalls++;
      return response.end(JSON.stringify(tabs.map(id => ({ id, url: id === preserved ? 'https://example.com/moved' : url }))));
    }
    closed.push(request.url!.replace('/json/close/', ''));
    response.end('Target is closing');
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  const file = (tab: string) => join(dir, `${tab}.json`);
  const now = Date.now();
  const aged = (now - CLOSE_AFTER_MS - 10_000) / 1000;
  try {
    const record = new TabRecord(dir, async host => {
      assert.equal(host, 'desk');
      linkCalls++;
      return endpoint;
    });
    for (const tab of tabs) {
      record.opened(tab, { endpoint, host: 'desk', url });
      utimesSync(file(tab), aged, aged);
    }
    const result = await record.closeUnused(now);
    assert.equal(linkCalls, 1);
    assert.equal(listCalls, 1);
    assert.deepEqual(result.sort(), expectedClosed.sort());
    assert.deepEqual(closed.sort(), expectedClosed.sort());
    assert.deepEqual(tabs.filter(tab => existsSync(file(tab))), [preserved]);
    assert.ok(Math.abs(statSync(file(preserved)).mtimeMs - now) < 2000, 'preserved tab mtime is deferred for a day');
  } finally {
    server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('multiple stale tabs on one unreachable remote host probe link once and defer all tab mtimes', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-offline-'));
  const tabs = Array.from({ length: 6 }, (_, index) => tabId(index + 10));
  const file = (tab: string) => join(dir, `${tab}.json`);
  const now = Date.now();
  const aged = (now - CLOSE_AFTER_MS - 10_000) / 1000;
  let linkCalls = 0;
  try {
    const record = new TabRecord(dir, async host => {
      assert.equal(host, 'sleeping');
      linkCalls++;
      throw new Error('offline');
    }, async () => assert.fail('fetch must not run when tunnel fails'));
    for (const tab of tabs) {
      record.opened(tab, { endpoint: 'http://127.0.0.1:20001', host: 'sleeping', url: 'https://example.com/' });
      utimesSync(file(tab), aged, aged);
    }
    assert.deepEqual(await record.closeUnused(now), []);
    assert.equal(linkCalls, 1);
    for (const tab of tabs) {
      assert.equal(existsSync(file(tab)), true);
      assert.ok(Math.abs(statSync(file(tab)).mtimeMs - now) < 2000, 'each unreachable tab is deferred for a day');
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('a failing /json/list defers all stale tabs on that remote host without closing them', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-list-fail-'));
  const tabs = Array.from({ length: 4 }, (_, index) => tabId(index + 20));
  const file = (tab: string) => join(dir, `${tab}.json`);
  const now = Date.now();
  const aged = (now - CLOSE_AFTER_MS - 10_000) / 1000;
  let listCalls = 0;
  let closeCalls = 0;
  const server = createServer((request, response) => {
    if (request.url === '/json/list') {
      listCalls++;
      response.writeHead(500);
      return response.end('error');
    }
    closeCalls++;
    response.end('Target is closing');
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    const record = new TabRecord(dir, async () => endpoint);
    for (const tab of tabs) {
      record.opened(tab, { endpoint, host: 'desk', url: 'https://example.com/' });
      utimesSync(file(tab), aged, aged);
    }
    assert.deepEqual(await record.closeUnused(now), []);
    assert.equal(listCalls, 1);
    assert.equal(closeCalls, 0);
    for (const tab of tabs) {
      assert.equal(existsSync(file(tab)), true);
      assert.ok(Math.abs(statSync(file(tab)).mtimeMs - now) < 2000);
    }
  } finally {
    server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('multiple stale local tabs on a dead loopback endpoint are all removed on ECONNREFUSED', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-dead-local-'));
  const tabs = Array.from({ length: 12 }, (_, index) => tabId(index + 30));
  const file = (tab: string) => join(dir, `${tab}.json`);
  const now = Date.now();
  const aged = (now - CLOSE_AFTER_MS - 10_000) / 1000;
  const ended = createServer();
  await new Promise<void>(resolve => ended.listen(0, '127.0.0.1', resolve));
  const { port } = ended.address() as AddressInfo;
  await new Promise(resolve => ended.close(resolve));
  const endpoint = `http://127.0.0.1:${port}`;
  let requests = 0;
  const countingFetch: typeof fetch = (input, init) => {
    requests++;
    return fetch(input, init);
  };
  try {
    const record = new TabRecord(dir, tunnel, countingFetch);
    for (const tab of tabs) {
      record.opened(tab, { endpoint });
      utimesSync(file(tab), aged, aged);
    }
    const closed = await record.closeUnused(now);
    assert.deepEqual(closed.sort(), tabs.sort());
    assert.deepEqual(tabs.filter(tab => existsSync(file(tab))), []);
    assert.ok(requests < tabs.length, `expected fewer requests than ${tabs.length} once ECONNREFUSED is observed, got ${requests}`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('a closed tab keeps its record until the browser confirms its context is gone', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-context-'));
  const real = globalThis.WebSocket;
  let refuse = true;
  let popup = true;
  globalThis.WebSocket = class extends EventTarget {
    constructor() { super(); setImmediate(() => this.dispatchEvent(new Event('open'))); }
    send(text: string) {
      const { method } = JSON.parse(text);
      const result = method === 'Target.getTargets' ? { targetInfos: popup ? [{ type: 'page', targetId: 'popup', browserContextId: 'ctx' }] : [] } : { browserContextIds: ['ctx'] };
      const data = JSON.stringify(method === 'Target.disposeBrowserContext' && refuse ? { error: { message: 'refused' } } : { result });
      setImmediate(() => this.dispatchEvent(new MessageEvent('message', { data })));
    }
    close() {}
  } as any;
  const request = async (url: any) => new Response('{"webSocketDebuggerUrl":"ws://fake"}', { status: String(url).includes('/json/close/') ? 404 : 200 });
  const tab = tabId(7), file = join(dir, `${tab}.json`);
  try {
    const record = new TabRecord(dir, undefined, request as typeof fetch);
    record.opened(tab, { endpoint: 'http://127.0.0.1:9444', context: 'ctx' });
    record.closed(tab);
    assert.ok(existsSync(file));
    const later = () => Date.now() + CLOSE_AFTER_MS + 1000;
    await record.closeUnused(later());
    assert.ok(existsSync(file), 'a popup still uses the context');
    popup = false;
    await record.closeUnused(later() + CLOSE_AFTER_MS);
    assert.ok(existsSync(file), 'a refused disposal is asked again');
    refuse = false;
    await record.closeUnused(later() + 2 * CLOSE_AFTER_MS);
    assert.ok(!existsSync(file));
  } finally {
    globalThis.WebSocket = real;
    rmSync(dir, { recursive: true, force: true });
  }
});
