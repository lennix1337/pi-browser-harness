import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { type AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { assertRuntime, PreDispatchError } from '../src/bridge-worker.ts';
import { Controller, render, type Args } from '../src/controller.ts';
import { cdpAlive, endpoint, installation, quotePath, recordedEndpoint, runtime, type Request } from '../src/client.ts';

const ok = (output = '', url = 'https://example.com/') => ({ status: 'ok', output, url });

function fixture(reply: (request: Request) => any = () => ok('done')) {
  const calls: Request[] = [];
  const controller = new Controller(async request => {
    calls.push(request);
    if (request.action === 'open') return { target: 'owned', session: 'explicit-session' };
    if (request.action === 'close') return { success: true };
    if (request.action === 'screenshot') return { data: Buffer.from('JPG').toString('base64'), format: 'jpeg', url: 'https://example.com/' };
    return reply(request);
  });
  return { controller, calls };
}

test('status is read-only; rejects unowned tabs and invalid actions before transport', async () => {
  const { controller, calls } = fixture();
  assert.equal((await controller.execute({})).isError, false);
  for (const action of ['exec', 'state', 'screenshot', 'close']) {
    const response = await controller.execute({ action, tab: 'personal', ...(action === 'exec' ? { code: '1' } : {}) });
    assert.equal(response.isError, true);
    assert.equal(response.value.status, 'invalid_input');
    assert.match(response.value.message, /not owned by this Pi session/);
  }
  for (const args of [{ action: 'unknown' }, { action: 'status', tab: 'personal' }]) assert.equal((await controller.execute(args)).isError, true);
  assert.deepEqual(calls, []);
});

test('the default endpoint is the browser the package started, whatever its port', () => {
  const home = mkdtempSync(join(tmpdir(), 'pbh-endpoint-'));
  try {
    assert.equal(recordedEndpoint(home), undefined);
    writeFileSync(join(home, 'browser.json'), '{broken');
    assert.equal(recordedEndpoint(home), undefined);
    writeFileSync(join(home, 'browser.json'), JSON.stringify({ endpoint: 'http://127.0.0.1:40745', pid: 1 }));
    assert.equal(recordedEndpoint(home), 'http://127.0.0.1:40745');
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test('removed actions answer with the replacement instead of a bare unknown-action error', async () => {
  const { controller, calls } = fixture();
  await controller.execute({ action: 'open' });
  const hint = /inspect -> state; click\/type\/evaluate\/navigate -> exec with click\(id\)\/type\(id,text\)\/js\(expr\)\/goto\(url\)/;
  for (const action of ['inspect', 'click', 'type', 'evaluate', 'navigate', 'network', 'intercept_start', 'intercept_status', 'intercept_stop']) {
    const response = await controller.execute({ action, tab: 'owned' } as any);
    assert.equal(response.value.status, 'invalid_input', action);
    assert.match(response.value.message, hint, action);
    assert.ok(response.value.message.includes(`"${action}"`), action);
  }
  const network = await controller.execute({ action: 'network' } as any);
  assert.match(network.value.message, /network\(urlContains=\.\.\.\)/);
  assert.doesNotMatch(network.value.message, /network\(filter\)/);
  const intercept = await controller.execute({ action: 'intercept_start' } as any);
  assert.match(intercept.value.message, /intercept\(rules\)/);
  assert.equal(calls.length, 1, 'only the open reached the transport');
});

test('loopback only; no URL credentials, query, fragment, path, remote or non-HTTP', async () => {
  for (const url of ['https://127.0.0.1:9222', 'http://example.com', 'file:///test', 'http://user:pass@127.0.0.1:9222', 'http://127.0.0.1:9222/path', 'http://127.0.0.1:9222/?x=1', 'http://127.0.0.1:9222/#x']) assert.throws(() => endpoint(url));
  assert.equal(endpoint('http://127.0.0.1:9222/'), 'http://127.0.0.1:9222');
  const { controller, calls } = fixture();
  for (const url of ['file:///test', 'javascript:alert(1)', 'https://user:password@example.com']) assert.equal((await controller.execute({ action: 'open', url })).isError, true);
  assert.deepEqual(calls, []);
});

test('open reports where exec is allowed; ownership, endpoint and session round-trip on every page action; closure confirmed', async () => {
  const { controller, calls } = fixture();
  const first = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', url: 'https://example.com' });
  assert.equal(first.value.tab, 'owned');
  assert.equal(first.value.endpoint, 'http://127.0.0.1:9444');
  assert.equal(first.value.exec, 'allowed');
  assert.equal(calls[1].action, 'exec');
  assert.equal(calls[1].code, 'goto("https://example.com")');
  await controller.execute({ action: 'exec', tab: 'owned', code: 'js("1")', timeout: 20 });
  assert.equal(calls[2].target, 'owned'); assert.equal(calls[2].session, 'explicit-session');
  assert.equal(calls[2].endpoint, 'http://127.0.0.1:9444');
  assert.equal(calls[2].timeout, 20);
  await controller.execute({ action: 'state', tab: 'owned', max: 500 });
  assert.equal(calls[3].action, 'state'); assert.equal(calls[3].max, 500);
  assert.equal(calls[3].session, 'explicit-session');
  const image = await controller.execute({ action: 'screenshot', tab: 'owned', full: true, maxWidth: 800 });
  assert.equal(Buffer.from(image.image!, 'base64').toString(), 'JPG');
  assert.equal(image.mimeType, 'image/jpeg');
  assert.equal(calls[4].full, true); assert.equal(calls[4].maxWidth, 800);
  assert.equal((await controller.execute({ action: 'close', tab: 'owned' })).isError, false);
  assert.equal((await controller.execute({ action: 'exec', tab: 'owned', code: '1' })).isError, true);
  assert.equal((await controller.execute({ action: 'state', tab: 'owned' })).isError, true);
});

test('every result starts with a JSON header line holding status, tab and url', async () => {
  const { controller } = fixture(() => ok('hello\nworld', 'https://example.com/next'));
  await controller.execute({ action: 'open' });
  const result = await controller.execute({ action: 'exec', tab: 'owned', code: 'print(1)' });
  const [header, ...body] = render(result.value).split('\n');
  assert.deepEqual(JSON.parse(header), { status: 'ok', tab: 'owned', url: 'https://example.com/next' });
  assert.equal(body.join('\n'), 'hello\nworld');
  const failure = await controller.execute({ action: 'exec', tab: 'nope', code: '1' });
  assert.equal(JSON.parse(render(failure.value).split('\n')[0]).status, 'invalid_input');
  assert.equal(JSON.parse(render((await controller.execute({})).value).split('\n')[0]).status, 'ok');
  const status = render((await controller.execute({})).value);
  assert.ok(status.split('\n').length > 1 && JSON.parse(status.split('\n')[1]).tabs.includes('owned'));
});

test('a cell that raised after an effect is reported uncertain, with the output printed so far and no replay', async () => {
  const { controller, calls } = fixture(() => ({ status: 'outcome_uncertain', output: '[ok] click [3]\n', error: 'TimeoutError: wait_for timed out', url: 'https://example.com/' }));
  await controller.execute({ action: 'open' });
  const result = await controller.execute({ action: 'exec', tab: 'owned', code: 'click(3)\nwait_for("x")' });
  assert.equal(result.isError, true);
  assert.equal(result.value.status, 'outcome_uncertain');
  assert.match(render(result.value), /\[ok\] click \[3\]/);
  assert.match(render(result.value), /TimeoutError/);
  assert.equal(calls.length, 2, 'one open plus exactly one exec attempt');
});

test('uncertain transport failures are never retried; a killed worker says the REPL restarted', async () => {
  let calls = 0;
  const controller = new Controller(async request => {
    calls++;
    if (request.action === 'open') return { target: 't', session: 's' };
    throw new Error('Deadline exceeded; external outcome uncertain. Inspect before retrying.');
  });
  await controller.execute({ action: 'open' });
  const result = await controller.execute({ action: 'exec', tab: 't', code: 'js("1")' });
  assert.equal(result.value.status, 'outcome_uncertain');
  assert.match(result.value.message, /REPL restarted, variables lost/);
  assert.equal(calls, 2);
  const python = new Controller(async request => {
    if (request.action === 'open') return { target: 't', session: 's' };
    throw new Error('boom');
  });
  await python.execute({ action: 'open' });
  assert.doesNotMatch((await python.execute({ action: 'exec', tab: 't', code: '1' })).value.message, /REPL restarted/, 'a plain error reply keeps the namespace');
});

test('failed open+goto preserves the created identity', async () => {
  let calls = 0;
  const controller = new Controller(async request => {
    calls++;
    if (request.action === 'open') return { target: 'new-owned', session: 's1' };
    throw new Error('Transport interrupted');
  });
  const result = await controller.execute({ action: 'open', url: 'https://example.com' });
  assert.equal(result.isError, true); assert.equal(result.value.status, 'outcome_uncertain');
  assert.equal(result.value.tab, 'new-owned'); assert.equal(calls, 2);
});

test('failed close retains ownership; undefined close response cannot pretend success', async () => {
  const controller = new Controller(async request => request.action === 'open' ? { target: 't', session: 's' } : {});
  await controller.execute({ action: 'open' });
  const result = await controller.execute({ action: 'close', tab: 't' });
  assert.equal(result.isError, true);
  assert.deepEqual((await controller.execute({})).value.tabs, ['t']);
});

test('bad arguments and pre-abort never dispatch', async () => {
  const { controller, calls } = fixture();
  await controller.execute({ action: 'open' });
  const invalid: Args[] = [{ action: 'exec', tab: 'owned', code: '' }, { action: 'exec', tab: 'owned' }, { action: 'exec', tab: 'owned', code: 'x'.repeat(65537) },
    { action: 'exec', tab: 'owned', code: '1', timeout: 0 }, { action: 'exec', tab: 'owned', code: '1', timeout: 301 },
    { action: 'state', tab: 'owned', max: 0 }, { action: 'screenshot', tab: 'owned', maxWidth: 10 }];
  for (const args of invalid) assert.equal((await controller.execute(args)).value.status, 'invalid_input', JSON.stringify(args));
  const abort = new AbortController(); abort.abort();
  assert.equal((await controller.execute({ action: 'state', tab: 'owned' }, abort.signal)).value.status, 'invalid_input');
  assert.equal(calls.length, 1);
});

test('requests of one session queue in order instead of being refused, and never overlap', async () => {
  const order: string[] = [];
  let running = 0, overlap = false;
  const controller = new Controller(async request => {
    if (request.action === 'open') return { target: 'own', session: 's' };
    running++; overlap ||= running > 1;
    order.push(`start ${request.code}`);
    await new Promise(resolve => setTimeout(resolve, 20));
    order.push(`end ${request.code}`);
    running--;
    return ok(String(request.code));
  });
  await controller.execute({ action: 'open' });
  const results = await Promise.all(['a', 'b', 'c'].map(code => controller.execute({ action: 'exec', tab: 'own', code })));
  assert.deepEqual(results.map(r => r.value.status), ['ok', 'ok', 'ok']);
  assert.deepEqual(order, ['start a', 'end a', 'start b', 'end b', 'start c', 'end c']);
  assert.equal(overlap, false);
});

test('a request aborted while queued never dispatches and does not block the ones behind it', async () => {
  let release!: () => void, sent: unknown[] = [];
  const controller = new Controller(async request => {
    if (request.action === 'open') return { target: 'own', session: 's' };
    sent.push(request.code);
    if (request.code === 'first') await new Promise<void>(resolve => { release = resolve; });
    return ok(String(request.code));
  });
  await controller.execute({ action: 'open' });
  const first = controller.execute({ action: 'exec', tab: 'own', code: 'first' });
  const abort = new AbortController();
  const second = controller.execute({ action: 'exec', tab: 'own', code: 'second' }, abort.signal);
  const third = controller.execute({ action: 'exec', tab: 'own', code: 'third' });
  abort.abort();
  assert.equal((await second).value.status, 'invalid_input');
  release();
  assert.equal((await first).value.status, 'ok');
  assert.equal((await third).value.status, 'ok');
  assert.deepEqual(sent, ['first', 'third']);
});

test('output over 12000 characters is cut in the result and kept whole behind a receipt', async () => {
  const big = Array.from({ length: 3000 }, (_, i) => `line ${i}`).join('\n');
  const { controller } = fixture(() => ok(big));
  await controller.execute({ action: 'open' });
  const result = await controller.execute({ action: 'exec', tab: 'owned', code: 'print(1)' });
  assert.ok(result.value.output.length <= 12100);
  assert.ok(result.value.output.includes('line 0') && result.value.output.includes('line 2999'), 'head and tail survive');
  assert.equal(result.value.totalChars, big.length);
  let current: any = (await controller.execute({ action: 'read', receipt: result.value.receipt, offset: 0, limit: 12000 })).value, text = current.preview;
  while (current.next) {
    current = (await controller.execute(current.next.arguments)).value;
    text += current.preview;
  }
  assert.equal(text, big);
  const receipt = result.value.receipt;
  assert.equal((await controller.execute({ action: 'read', receipt, offset: -1 })).isError, true);
  for (let i = 0; i < 8; i++) await controller.execute({ action: 'exec', tab: 'owned', code: 'print(2)' });
  assert.equal((await controller.execute({ action: 'read', receipt })).isError, true, 'only the latest 8 receipts are kept');
});

test('controllers cannot address another session tabs', async () => {
  const a = fixture(), b = fixture();
  await a.controller.execute({ action: 'open' });
  assert.equal((await b.controller.execute({ action: 'close', tab: 'owned' })).isError, true);
  assert.equal(b.calls.length, 0);
});

test('the page a tab shows rides in the header, and is never invented', async () => {
  const controller = new Controller(async request => {
    if (request.action === 'open') return { target: 'owned', session: 's' };
    return request.code === 'blank' ? { status: 'ok', output: '' } : ok('x', 'https://accounts.google.com/o/oauth2/consent');
  });
  await controller.execute({ action: 'open' });
  const shown = await controller.execute({ action: 'exec', tab: 'owned', code: 'x' });
  assert.equal(JSON.parse(render(shown.value).split('\n')[0]).url, 'https://accounts.google.com/o/oauth2/consent');
  const blank = await controller.execute({ action: 'exec', tab: 'owned', code: 'blank' });
  assert.equal(JSON.parse(render(blank.value).split('\n')[0]).url, undefined);
});

test('a tab the browser no longer has is released on close instead of staying owned forever', async () => {
  const gone = new Controller(async request => {
    if (request.action === 'open') return { target: 't', session: 's' };
    throw new Error('{"code":-32602,"message":"No target with given id found"}');
  });
  await gone.execute({ action: 'open' });
  const closed = await gone.execute({ action: 'close', tab: 't' });
  assert.equal(closed.isError, false);
  assert.deepEqual((await gone.execute({})).value.tabs, []);
  assert.equal((await gone.execute({ action: 'state', tab: 't' })).value.status, 'invalid_input', 'the released handle is no longer addressable');
  const other = new Controller(async request => {
    if (request.action === 'open') return { target: 't', session: 's' };
    throw new Error('Deadline exceeded; external outcome uncertain.');
  });
  await other.execute({ action: 'open' });
  assert.equal((await other.execute({ action: 'close', tab: 't' })).value.status, 'outcome_uncertain');
  assert.deepEqual((await other.execute({})).value.tabs, ['t'], 'an uncertain close keeps the handle');
});




test('a timed-out call says when its browser no longer answers, and status shows it too', async () => {
  const probed: string[] = [];
  let up = false;
  const controller = new Controller(async request => {
    if (request.action === 'open') return { target: 't', session: 's' };
    throw new Error('Deadline exceeded; external outcome uncertain. Inspect before retrying.');
  }, async origin => { probed.push(origin); return up; });
  await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444' });
  const dead = await controller.execute({ action: 'exec', tab: 't', code: 'js("document.title")' });
  assert.equal(dead.value.status, 'outcome_uncertain');
  assert.equal(dead.value.browser, 'unreachable');
  assert.match(dead.value.recovery, /http:\/\/127\.0\.0\.1:9444 does not answer.*npm run browser -- start/);
  assert.deepEqual(probed, ['http://127.0.0.1:9444']);
  const status = await controller.execute({ action: 'status' });
  assert.deepEqual(status.value.browsers, { 'http://127.0.0.1:9444': 'unreachable' });
  up = true;
  const slow = await controller.execute({ action: 'exec', tab: 't', code: 'js("document.title")' });
  assert.equal(slow.value.browser, undefined);
  assert.match(slow.value.recovery, /^Do not replay an effect/);
  assert.deepEqual((await controller.execute({ action: 'status' })).value.browsers, { 'http://127.0.0.1:9444': 'up' });
});

test('status without owned tabs probes nothing', async () => {
  const probed: string[] = [];
  const controller = new Controller(async () => ({}), async origin => { probed.push(origin); return true; });
  assert.equal((await controller.execute({})).value.browsers, undefined);
  assert.deepEqual(probed, []);
});

test('an unknown action or field names itself and lists what the action accepts', async () => {
  const { controller, calls } = fixture();
  await controller.execute({ action: 'open' });
  const field = await controller.execute({ action: 'state', tab: 'owned', selector: 'body' } as any);
  assert.equal(field.value.status, 'invalid_input');
  assert.match(field.value.message, /unknown field "selector" for state; accepts: action, tab, max/i);
  const action = await controller.execute({ action: 'stat', tab: 'owned' } as any);
  assert.match(action.value.message, /unknown action "stat"; actions: status, open, exec, state, screenshot, close, read/i);
  assert.equal(calls.length, 1);
});

test('a cell that dies mid-run returns the output it had printed and reports it as progress', async () => {
  const controller = new Controller(async (request, _signal, progress) => {
    if (request.action === 'open') return { target: 't', session: 's' };
    progress?.('tab 1\n'); progress?.('tab 2\n');
    throw new Error('Aborted; external outcome uncertain');
  });
  await controller.execute({ action: 'open' });
  const seen: string[] = [];
  const result = await controller.execute({ action: 'exec', tab: 't', code: 'loop()' }, undefined, text => seen.push(text));
  assert.equal(result.value.status, 'outcome_uncertain');
  assert.equal(result.value.output, 'tab 1\ntab 2\n');
  assert.deepEqual(seen, ['tab 1\n', 'tab 1\ntab 2\n']);
});

test('exec progress ignores empty chunks and stops invoking the callback after PARTIAL_LIMIT', async () => {
  const chunk = 'x'.repeat(100_000);
  const controller = new Controller(async (request, _signal, progress) => {
    if (request.action === 'open') return { target: 't', session: 's' };
    progress?.('');
    progress?.(chunk);
    progress?.(chunk);
    progress?.('dropped-1');
    progress?.('dropped-2');
    return { status: 'ok', output: 'done' };
  });
  await controller.execute({ action: 'open' });
  const seen: string[] = [];
  const result = await controller.execute({ action: 'exec', tab: 't', code: 'chatty()' }, undefined, text => seen.push(text));
  assert.equal(result.value.status, 'ok');
  assert.equal(seen.length, 2);
  assert.equal(seen[0].length, 100_000);
  assert.equal(seen[1].length, 200_000);
});

test('cdpAlive rejects HTTP redirects without contacting the Location target', async () => {
  const targetHits: Array<string | undefined> = [];
  const targetServer = createServer((req, res) => {
    targetHits.push(req.url);
    res.writeHead(200).end('{"marker":"reached"}');
  });
  await new Promise<void>(resolve => targetServer.listen(0, '127.0.0.1', resolve));
  const targetPort = (targetServer.address() as AddressInfo).port;
  const redirectServer = createServer((req, res) => {
    if (req.url === '/json/version') {
      res.writeHead(302, { Location: `http://127.0.0.1:${targetPort}/probe-marker` }).end();
      return;
    }
    res.writeHead(404).end();
  });
  await new Promise<void>(resolve => redirectServer.listen(0, '127.0.0.1', resolve));
  const redirectPort = (redirectServer.address() as AddressInfo).port;
  const redirectOrigin = `http://127.0.0.1:${redirectPort}`;
  try {
    assert.equal(await cdpAlive(redirectOrigin), false);
    const controller = new Controller(async () => { throw new Error('open failed'); });
    const outcome = await controller.execute({ action: 'open', endpoint: redirectOrigin });
    assert.equal(outcome.isError, true);
    assert.equal(outcome.value.status, 'outcome_uncertain');
    assert.equal(outcome.value.browser, 'unreachable');
    assert.deepEqual(targetHits, []);
  } finally {
    redirectServer.closeAllConnections();
    targetServer.closeAllConnections();
    await Promise.all([
      new Promise<void>(resolve => redirectServer.close(() => resolve())),
      new Promise<void>(resolve => targetServer.close(() => resolve())),
    ]);
  }
});

test('open validates viewport and colorScheme before dispatch and forwards them before goto', async () => {
  const { controller, calls } = fixture();
  const invalid: unknown[] = [
    { action: 'open', viewport: '375x812' },
    { action: 'open', viewport: { width: 0, height: 800 } },
    { action: 'open', viewport: { width: 375, height: -10 } },
    { action: 'open', viewport: { width: 375, height: 812, deviceScaleFactor: 0 } },
    { action: 'open', viewport: { width: 375, height: 812, deviceScaleFactor: 11 } },
    { action: 'open', viewport: { width: 375, height: 812, mobile: 'yes' } },
    { action: 'open', viewport: { width: 375, height: 812, extra: true } },
    { action: 'open', colorScheme: 'sepia' },
  ];
  for (const args of invalid) {
    const res = await controller.execute(args as Args);
    assert.equal(res.isError, true, JSON.stringify(args));
    assert.equal(res.value.status, 'invalid_input', JSON.stringify(args));
  }
  assert.equal(calls.length, 0);

  const valid = fixture();
  const opened = await valid.controller.execute({
    action: 'open',
    endpoint: 'http://127.0.0.1:9444',
    url: 'https://example.com',
    viewport: { width: 390, height: 844, deviceScaleFactor: 2, mobile: true },
    colorScheme: 'dark',
  });
  assert.equal(opened.isError, false);
  assert.deepEqual(opened.value.viewport, { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
  assert.equal(opened.value.colorScheme, 'dark');
  assert.equal(valid.calls.length, 2);
  assert.equal(valid.calls[0].action, 'open');
  assert.deepEqual(valid.calls[0].viewport, { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
  assert.equal(valid.calls[0].colorScheme, 'dark');
  assert.equal(valid.calls[1].action, 'exec');
  assert.equal(valid.calls[1].code, 'goto("https://example.com")');
});

test('reconnect attaches a note naming cleared overrides on screenshot, exec, and state, and notes lost prior overrides on worker restart', async () => {
  let step = 0;
  const controller = new Controller(async request => {
    if (request.action === 'open') {
      return {
        target: 'owned',
        session: 's0',
        viewport: { width: 390, height: 844, deviceScaleFactor: 1, mobile: false },
        colorScheme: 'dark',
      };
    }
    step++;
    if (request.action === 'screenshot') {
      return {
        data: Buffer.from('JPG').toString('base64'),
        format: 'jpeg',
        width: 390,
        height: 844,
        url: 'https://example.com/',
        session: `s${step}`,
        kept: true,
        cleared: ['viewport', 'emulation'],
      };
    }
    if (request.action === 'exec') {
      return {
        ...ok('ok'),
        session: `s${step}`,
        kept: true,
        cleared: ['viewport', 'emulation', 'interception'],
      };
    }
    return {
      ...ok('state'),
      session: `s${step}`,
      kept: false,
      cleared: [],
    };
  });

  const opened = await controller.execute({ action: 'open', viewport: { width: 390, height: 844 }, colorScheme: 'dark' });
  assert.deepEqual(opened.value.viewport, { width: 390, height: 844, deviceScaleFactor: 1, mobile: false });
  assert.equal(opened.value.colorScheme, 'dark');

  const shot = await controller.execute({ action: 'screenshot', tab: 'owned' });
  assert.equal(shot.isError, false);
  assert.match(shot.value.note, /made again.*variables kept; cleared overrides: viewport, emulation\./);

  const cell = await controller.execute({ action: 'exec', tab: 'owned', code: '1' });
  assert.equal(cell.isError, false);
  assert.match(cell.value.note, /made again.*variables kept; cleared overrides: viewport, emulation, interception\./);

  const st = await controller.execute({ action: 'state', tab: 'owned' });
  assert.equal(st.isError, false);
  assert.match(st.value.note, /made again.*variables lost; cleared overrides: viewport, emulation\./);
});

test('open validates isolatedContext before dispatch and treats default as default context', async () => {
  const { controller, calls } = fixture();
  const invalid: unknown[] = [
    { action: 'open', isolatedContext: '' },
    { action: 'open', isolatedContext: 'user a' },
    { action: 'open', isolatedContext: '../escape' },
    { action: 'open', isolatedContext: 'user.a' },
    { action: 'open', isolatedContext: 'a'.repeat(65) },
    { action: 'open', isolatedContext: 42 },
  ];
  for (const args of invalid) {
    const res = await controller.execute(args as Args);
    assert.equal(res.isError, true, JSON.stringify(args));
    assert.equal(res.value.status, 'invalid_input', JSON.stringify(args));
  }
  assert.equal(calls.length, 0);

  const def = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', isolatedContext: 'default' });
  assert.equal(def.isError, false);
  assert.equal(def.value.isolatedContext, undefined);
  assert.equal(calls[0].isolatedContext, undefined);
  assert.equal(calls[0].browserContextId, undefined);
});

test('isolatedContext tracks browserContextId per (endpoint, name), surfaces status metadata, and disposes only on last tab close', async () => {
  const calls: Request[] = [];
  let seq = 0;
  let ctxSeq = 0;
  const controller = new Controller(async request => {
    calls.push(request);
    if (request.action === 'open') {
      const target = `tab-${++seq}`;
      const browserContextId = request.isolatedContext
        ? (request.browserContextId ?? `ctx-${++ctxSeq}`)
        : undefined;
      return {
        target,
        session: `s-${seq}`,
        ...(request.isolatedContext ? { isolatedContext: request.isolatedContext, browserContextId } : {}),
      };
    }
    if (request.action === 'close') return { success: true };
    return ok('done');
  });

  const a1 = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', isolatedContext: 'user-a' });
  assert.equal(a1.isError, false);
  assert.equal(a1.value.isolatedContext, 'user-a');
  assert.equal(calls[0].isolatedContext, 'user-a');
  assert.equal(calls[0].browserContextId, undefined);

  const a2 = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', isolatedContext: 'user-a' });
  assert.equal(a2.isError, false);
  assert.equal(a2.value.isolatedContext, 'user-a');
  assert.equal(calls[1].browserContextId, 'ctx-1');

  const b1 = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', isolatedContext: 'user-b' });
  assert.equal(b1.isError, false);
  assert.equal(calls[2].browserContextId, undefined);

  const otherEndpoint = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9555', isolatedContext: 'user-a' });
  assert.equal(otherEndpoint.isError, false);
  assert.equal(calls[3].browserContextId, undefined);


  const closeA1 = await controller.execute({ action: 'close', tab: 'tab-1' });
  assert.equal(closeA1.isError, false);

  const closeA2 = await controller.execute({ action: 'close', tab: 'tab-2' });
  assert.equal(closeA2.isError, false);
  assert.equal(calls[5].browserContextId, 'ctx-1');

  const a3 = await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', isolatedContext: 'user-a' });
  assert.equal(a3.isError, false);
  assert.equal(calls[6].browserContextId, 'ctx-1', 'the bridge asks the browser whether it still exists');
});

test('host open with isolatedContext marks profile isolated and does not claim everyday logins', async () => {
  const controller = new Controller(
    async request => ({ target: 'tab-h', session: 's-h', isolatedContext: request.isolatedContext, browserContextId: 'ctx-h' }),
    async () => true,
    undefined,
    async () => 'http://127.0.0.1:19222',
  );
  const res = await controller.execute({ action: 'open', host: 'desk', isolatedContext: 'signup-test' });
  assert.equal(res.isError, false);
  assert.equal(res.value.profile, 'isolated');
  assert.equal(res.value.isolatedContext, 'signup-test');
  assert.match(res.value.note, /isolated context "signup-test" on desk/);
  assert.doesNotMatch(res.value.note, /logins of that profile/);
});

test('adopted child tabs inherit parent context/host, appear in status and action results, and are removed when destroyed', async () => {
  const calls: Request[] = [];
  const controller = new Controller(
    async request => {
      calls.push(request);
      if (request.action === 'open') return { target: 'parent-1', session: 's-1', isolatedContext: 'oauth', browserContextId: 'ctx-1' };
      if (request.action === 'exec' && request.code === 'open-popup') {
        return {
          ...ok('clicked', 'https://app.example/login'),
          adoptedTabs: [
            { target: 'child-1', session: 's-2', opener: 'parent-1', url: 'https://idp.example/auth', browserContextId: 'ctx-1' },
            { target: 'unowned-1', session: 's-9', opener: 'stranger', url: 'https://personal.example/' },
          ],
        };
      }
      if (request.action === 'exec' && request.target === 'child-1' && request.code === 'finish-auth') {
        return {
          ...ok('done', 'https://idp.example/done'),
          destroyedTabs: ['child-1'],
        };
      }
      if (request.action === 'state' && request.target === 'child-1') {
        return ok('[1] button "Allow"', 'https://idp.example/consent');
      }
      if (request.action === 'close') return { success: true };
      return ok('ok');
    },
    async () => true,
    undefined,
    async () => 'http://127.0.0.1:19222',
  );

  await controller.execute({ action: 'open', host: 'desk', isolatedContext: 'oauth' });
  const trigger = await controller.execute({ action: 'exec', tab: 'parent-1', code: 'open-popup' });
  assert.equal(trigger.isError, false);
  assert.deepEqual(trigger.value.adoptedTabs, [{ tab: 'child-1', opener: 'parent-1', url: 'https://idp.example/auth' }]);
  assert.equal(controller.contextOf('child-1'), 'ctx-1');
  assert.deepEqual(controller.recordOf('child-1'), {
    endpoint: 'http://127.0.0.1:19222',
    host: 'desk',
    url: 'https://idp.example/auth',
    context: 'ctx-1',
  });

  const st = await controller.execute({ action: 'status' });
  assert.deepEqual(st.value.tabs, ['parent-1', 'child-1']);
  assert.deepEqual(st.value.childTabs, [{ tab: 'child-1', opener: 'parent-1', url: 'https://idp.example/auth' }]);

  const denied = await controller.execute({ action: 'state', tab: 'unowned-1' });
  assert.equal(denied.isError, true);
  assert.equal(denied.value.status, 'invalid_input');

  const childState = await controller.execute({ action: 'state', tab: 'child-1' });
  assert.equal(childState.isError, false);
  assert.equal(calls.at(-1)?.host, 'desk');
  assert.equal(calls.at(-1)?.browserContextId, 'ctx-1');
  assert.deepEqual((await controller.execute({ action: 'status' })).value.childTabs, [
    { tab: 'child-1', opener: 'parent-1', url: 'https://idp.example/consent' },
  ]);

  const finished = await controller.execute({ action: 'exec', tab: 'child-1', code: 'finish-auth' });
  assert.equal(finished.isError, false);
  assert.deepEqual(finished.value.destroyedTabs, ['child-1']);
  assert.deepEqual((await controller.execute({ action: 'status' })).value.tabs, ['parent-1']);
  assert.equal((await controller.execute({ action: 'status' })).value.childTabs, undefined);
  assert.equal((await controller.execute({ action: 'state', tab: 'child-1' })).isError, true);
});

test('controller enforces 16-tab limit across opened and adopted child tabs with a warning', async () => {
  let seq = 0;
  const controller = new Controller(async request => {
    if (request.action === 'open') {
      seq++;
      return { target: `t-${seq}`, session: `s-${seq}` };
    }
    return {
      ...ok('spawned'),
      adoptedTabs: [
        { target: 'child-ok', session: 'sc-1', opener: 't-1', url: 'https://example.com/1' },
        { target: 'child-over', session: 'sc-2', opener: 't-1', url: 'https://example.com/2' },
      ],
    };
  });

  for (let i = 0; i < 15; i++) await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444' });
  const res = await controller.execute({ action: 'exec', tab: 't-1', code: 'spawn()' });
  assert.equal(res.isError, false);
  assert.deepEqual(res.value.adoptedTabs, [{ tab: 'child-ok', opener: 't-1', url: 'https://example.com/1' }]);
  assert.equal(res.value.warnings?.length, 1);
  assert.match(res.value.warnings[0], /child-over.*16 owned tabs limit reached/);
  assert.equal((await controller.execute({ action: 'status' })).value.tabs.length, 16);
  assert.equal((await controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444' })).isError, true);
});

test('child tabs survive a full limit with a closure, a closed opener and an open that adopts twice', async () => {
  const child = (target: string, opener: string) => ({ target, session: `s-${target}`, opener, url: `https://example.com/${target}` });
  let seq = 0, reply: Record<string, unknown> = {};
  const controller = new Controller(async request => request.action === 'open'
    ? { target: `t-${++seq}`, session: `s-${seq}`, ...reply }
    : { ...ok(), ...reply });
  const open = (url?: string) => controller.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', ...(url ? { url } : {}) });

  for (let i = 0; i < 16; i++) await open();
  reply = { destroyedTabs: ['t-2'], adoptedTabs: [child('grandchild', 't-2')] };
  const swapped = await controller.execute({ action: 'exec', tab: 't-1', code: 'spawn()' });
  assert.deepEqual((swapped.value.adoptedTabs as { tab: string }[]).map(item => item.tab), ['grandchild']);
  assert.equal(swapped.value.warnings, undefined);

  let replies = 0;
  const twice = new Controller(async request => ({ ...(request.action === 'open' ? { target: 'p', session: 's' } : ok()), adoptedTabs: [child(`c-${++replies}`, 'p')] }));
  const opened = await twice.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444', url: 'https://example.com/' });
  assert.deepEqual((opened.value.adoptedTabs as { tab: string }[]).map(item => item.tab), ['c-1', 'c-2']);
});

test('open fails before start when the Python runtime is missing and returns status error with a quoted setup command', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'pbh missing runtime '));
  try {
    let starts = 0, sends = 0;
    const missing = join(dir, '.venv', 'bin', 'python');
    const controller = new Controller(
      async () => { sends++; return { target: 't', session: 's' }; },
      async () => false,
      async () => { starts++; return { endpoint: 'http://127.0.0.1:9444' }; },
      undefined,
      () => assertRuntime({ python: missing, args: [] }, dir),
    );
    const result = await controller.execute({ action: 'open' });
    assert.equal(starts, 0, 'start must not launch a browser when runtime is missing');
    assert.equal(sends, 0, 'transport must not be called when runtime preflight fails');
    assert.equal(result.isError, true);
    assert.equal(result.value.status, 'error');
    assert.match(result.value.message, /Runtime missing\. Run cd ".*" && npm run setup/);
    assert.ok(result.value.message.includes(quotePath(dir)));
    assert.match(result.value.recovery, /Nothing reached a page/);
    assert.doesNotMatch(result.value.recovery, /Read the owned tab state/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('PreDispatchError during hello returns status error with pre-dispatch recovery instead of outcome_uncertain', async () => {
  const onOpen = new Controller(
    async () => { throw new PreDispatchError('endpoint refused'); },
    async () => true,
  );
  const openFailed = await onOpen.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444' });
  assert.equal(openFailed.isError, true);
  assert.equal(openFailed.value.status, 'error');
  assert.equal(openFailed.value.message, 'endpoint refused');
  assert.match(openFailed.value.recovery, /Nothing reached a page; no tab was opened/);
  assert.doesNotMatch(openFailed.value.recovery, /Read the owned tab state/);

  let step = 0;
  const onOwned = new Controller(
    async request => {
      step++;
      if (request.action === 'open') return { target: 't1', session: 's1' };
      if (step === 2) throw new PreDispatchError('Deadline exceeded');
      throw new Error('Bridge worker exited during the request; outcome uncertain. Inspect before retrying.');
    },
    async () => true,
  );
  await onOwned.execute({ action: 'open', endpoint: 'http://127.0.0.1:9444' });
  const preDispatch = await onOwned.execute({ action: 'exec', tab: 't1', code: 'click(1)' });
  assert.equal(preDispatch.isError, true);
  assert.equal(preDispatch.value.status, 'error');
  assert.equal(preDispatch.value.tab, 't1');
  assert.match(preDispatch.value.recovery, /Nothing reached the page; the bridge worker failed before dispatch/);

  const postDispatch = await onOwned.execute({ action: 'exec', tab: 't1', code: 'click(1)' });
  assert.equal(postDispatch.isError, true);
  assert.equal(postDispatch.value.status, 'outcome_uncertain');
  assert.match(postDispatch.value.recovery, /^Do not replay an effect/);
});

test('quotePath, runtime, and installation shell-quote paths containing spaces and special characters', () => {
  assert.equal(quotePath('/tmp/my dir/pi-browser', 'linux'), '"/tmp/my dir/pi-browser"');
  assert.equal(quotePath('/tmp/a$b`c"d\\e', 'linux'), '"/tmp/a\\$b\\`c\\"d\\\\e"');
  assert.equal(quotePath('C:\\Users\\My User\\pi-browser', 'win32'), '"C:\\Users\\My User\\pi-browser"');

  const dir = mkdtempSync(join(tmpdir(), 'pbh spaces path '));
  try {
    writeFileSync(join(dir, 'pyproject.toml'), 'dependencies = [\n  "browser-harness==0.2.0",\n]\n');
    const site = join(dir, '.venv', process.platform === 'win32' ? 'Lib' : 'lib/python3.12', 'site-packages', 'browser_harness-0.1.0.dist-info');
    mkdirSync(site, { recursive: true });

    const rt = runtime(dir);
    assert.equal(rt.version, 'browser-harness 0.1.0');
    assert.equal(rt.outdated, `browser-harness 0.2.0 is pinned but 0.1.0 is installed: run cd ${quotePath(dir)} && npm run setup`);

    const info = installation(dir);
    assert.equal(info.setup, `cd ${quotePath(dir)} && npm run setup`);
    assert.equal(info.start, `cd ${quotePath(dir)} && npm run browser -- start`);
    assert.equal(info.outdated, rt.outdated);

    if (process.platform !== 'win32') {
      const resolved = execFileSync('/bin/sh', ['-c', `cd ${quotePath(dir)} && pwd`], { encoding: 'utf8' }).trim();
      assert.equal(resolved, info.root);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
