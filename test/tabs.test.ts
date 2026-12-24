import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, rmSync, utimesSync } from 'node:fs';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { CLOSE_AFTER_MS, TabRecord } from '../src/tabs.ts';
import { tunnel } from '../src/tunnel.ts';

const [OLD, RECENT, FAR, LEFT, TAKEN, ORPHAN] = ['A', 'B', 'C', 'D', 'E', 'F'].map(letter => letter.repeat(32)) as [string, string, string, string, string, string];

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
