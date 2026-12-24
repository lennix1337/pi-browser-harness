import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, rmSync } from 'node:fs';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { CLOSE_AFTER_MS, TabRecord } from '../src/tabs.ts';
import { tunnel } from '../src/tunnel.ts';

const [OLD, RECENT, FAR, ORPHAN] = ['A', 'B', 'C', 'D'].map(letter => letter.repeat(32)) as [string, string, string, string];

test('only recorded tabs without use for a day are closed, and one out of reach stays recorded', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'browser-tabs-'));
  const asked: string[] = [];
  const server = createServer((request, response) => { asked.push(request.url!); response.end('Target is closing'); });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  const now = Date.now(), aged = now - CLOSE_AFTER_MS - 1000;
  try {
    const record = new TabRecord(dir, async () => { throw new Error('that PC is off'); });
    for (const tab of [OLD, RECENT]) record.opened(tab, { endpoint });
    record.opened(FAR, { endpoint, host: 'desk' });
    for (const tab of [OLD, FAR]) record.used(tab, aged);
    assert.deepEqual(await record.closeUnused(now), [OLD]);
    assert.deepEqual(asked, [`/json/close/${OLD}`]);
    assert.deepEqual([OLD, RECENT, FAR].map(tab => existsSync(join(dir, `${tab}.json`))), [false, true, true]);
    await new Promise(resolve => { server.close(resolve); server.closeAllConnections(); });
    record.opened(ORPHAN, { endpoint });
    record.used(ORPHAN, aged);
    assert.deepEqual(await record.closeUnused(now), [ORPHAN], 'the tabs of a browser that ended are gone with it');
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
