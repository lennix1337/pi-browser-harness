import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createServer } from 'node:http';
import { existsSync, mkdtempSync, mkdirSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { BridgeSession } from '../src/bridge-worker.ts';
import { installation } from '../src/client.ts';
import { Controller } from '../src/controller.ts';
import { CLOSE_AFTER_MS, TabRecord } from '../src/tabs.ts';
import { load } from './loader.ts';

const home = mkdtempSync(join(process.env.RUNNER_TEMP ?? tmpdir(), 'pi-browser-real-'));
process.env.PI_BROWSER_HARNESS_HOME = home;
for (const name of ['PROFILE', 'PROXY', 'CDP_URL']) delete process.env['PI_BROWSER_HARNESS_' + name];
for (const name of ['DISPLAY', 'WAYLAND_DISPLAY']) delete process.env[name];
const output = resolve(process.env.PI_BROWSER_HARNESS_EVIDENCE ?? '../local-validation/runs/browser-harness', 'smoke-' + Date.now());
mkdirSync(output, { recursive: true });
let writes = 0;
const received: { method?: string; url?: string; body: string; header: string | string[] | undefined; removed: string | string[] | undefined }[] = [];
const app = createServer((req, res) => {
  if (req.url?.startsWith('/capture')) {
    let body = '';
    req.setEncoding('utf8');
    req.on('data', chunk => { body += chunk; });
    req.on('end', () => {
      const record = { method: req.method, url: req.url, body, header: req.headers['x-edit'], removed: req.headers['x-remove'] };
      received.push(record);
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(record));
    });
    return;
  }
  if (req.url?.startsWith('/mock-ok')) {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ ok: true }));
    return;
  }
  if (req.url === '/auth-cookie') {
    res.setHeader('Set-Cookie', 'sid=secret-http-only; HttpOnly; Path=/');
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end('<title>Auth</title><p>Logged in</p>');
    return;
  }
  if (req.url === '/echo-cookie') {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ cookie: req.headers.cookie ?? '' }));
    return;
  }
  if (req.url === '/popup-api') {
    setTimeout(() => {
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ popup: true }));
    }, 50);
    return;
  }
  if (req.method === 'POST' && req.url === '/save') { writes++; res.end('Saved through browser'); return; }
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  if (req.url === '/sentinel') { res.end('<title>Sentinel untouched</title><input id="draft" value="unsaved sentinel draft">'); return; }
  if (req.url === '/popup-host') {
    res.end('<title>Popup host</title><button id="open-pop" onclick="window.open(\'/popup-child\', \'oauth\', \'width=500,height=400\')">Open popup</button><a id="blank-link" href="/popup-blank" target="_blank">Open blank</a>');
    return;
  }
  if (req.url === '/popup-child') {
    res.end('<title>Popup child</title><p id="status">Popup ready</p><button id="nested" onclick="window.open(\'/popup-grandchild\', \'nested\', \'width=400,height=300\')">Open nested</button><button id="self-close" onclick="window.close()">Finish</button><script>fetch("/popup-api").then(r=>r.json()).then(d=>{document.querySelector("#status").textContent="Loaded "+d.popup;});</script>');
    return;
  }
  if (req.url === '/popup-grandchild') {
    res.end('<title>Popup grandchild</title><p>Nested popup</p><button id="close-grand" onclick="window.close()">Close nested</button>');
    return;
  }
  if (req.url === '/popup-blank') {
    res.end('<title>Popup blank</title><p>Blank target</p>');
    return;
  }
  res.end('<title>Harness real flow</title><label>Name <input id="name" aria-label="Name"></label><button id="save" onclick="fetch(\'/save\',{method:\'POST\'}).then(r=>r.text()).then(text=>document.querySelector(\'#result\').textContent=text+\': \'+document.querySelector(\'#name\').value)">Save</button><p id="result" role="status">Waiting</p>');
});
await new Promise<void>(resolve => app.listen(0, '127.0.0.1', resolve));
const port = (app.address() as any).port;
const base = 'http://127.0.0.1:' + port;
const { tool, shutdown, cleanup } = await load();
let endpoint: string, mainTab: string | undefined, sentinel: string | undefined, crashTab: string | undefined;
const crashBridge = new BridgeSession();
const crashController = new Controller((request, signal) => crashBridge.send(request, signal));
const observations: Record<string, unknown> = { head: installation().head, upstream: installation().version, externalInference: 0 };
async function call(who: string, args: any) {
  const result = await tool.execute('smoke-' + who, args, undefined, undefined, owner(who));
  assert.equal(result.isError, false, JSON.stringify(result.details));
  return { ...result, details: result.details as Record<string, any> };
}
function owner(id: string) { return { sessionManager: { getSessionId: () => id } } as any; }
const text = (result: { content: any[] }) => (result.content[0] as { text: string }).text;

async function cell(who: string, tab: string | undefined, code: string, timeout?: number) {
  const reply = await call(who, { action: 'exec', tab, code, ...(timeout ? { timeout } : {}) });
  const [header, ...body] = text(reply).split('\n');
  assert.equal(JSON.parse(header).status, 'ok');
  return { header: JSON.parse(header), output: body.join('\n') };
}
const pageCount = async () => (await (await fetch(endpoint + '/json/list')).json() as { type: string }[]).filter(target => target.type === 'page').length;
/** Waits for a page to close by itself, up to 10 s; the caller asserts the count. */
async function pagesDownTo(count: number) {
  for (const end = Date.now() + 10_000; await pageCount() > count && Date.now() < end;) await new Promise(resolve => setTimeout(resolve, 50));
}
const nodeId = (listing: string, role: string, name: string) => Number(new RegExp(`\\[(\\d+)\\] ${role} "${name}"`).exec(listing)?.[1]);
const fetchCapture = (path = '/capture?token=fixture-secret', method = 'POST') => `fetch(${JSON.stringify(path)},{method:${JSON.stringify(method)},headers:{'X-Remove':'old','Content-Type':'text/plain'},${method === 'GET' ? '' : "body:'original',"}}).then(r=>r.json())`;
// external: Chrome reports a page fetch() as XHR; Blood reports it as Fetch.
const { isBlood } = await import('../scripts/browser.mjs');
const fetchType = isBlood(process.env.PI_BROWSER_HARNESS_EXECUTABLE ?? '') ? 'Fetch' : 'XHR';
const rules = () => `[{"match": {"urlPattern": "${base}/capture*", "urlContains": "/capture", "method": "POST", "resourceType": "${fetchType}"},
  "edit": {"url": "${base}/capture-edited", "method": "PUT", "headers": {"X-Edit": "changed", "x-remove": None}, "postData": "Edited á body"}, "maxMatches": 2}]`;
const jsonOf = (expression: string) => `import json\nprint(json.dumps(js(${JSON.stringify(expression)})))`;
let primary: unknown;
try {
  if (process.platform === 'linux') {
    const together = await Promise.all(['task-owner', 'sentinel-owner'].map(who => call(who, { action: 'open' })));
    endpoint = together[0].details.endpoint;
    assert.equal(together[1].details.endpoint, endpoint, 'opens at the same time share the browser that one start opened');
  } else endpoint = JSON.parse(execFileSync(process.execPath, ['scripts/browser.mjs', 'start', '--headless'], { encoding: 'utf8', env: process.env })).endpoint;
  observations.endpoint = endpoint;
  sentinel = (await call('sentinel-owner', { action: 'open', endpoint, url: base + '/sentinel' })).details.tab;
  await cell('sentinel-owner', sentinel, 'wait_for(lambda: js("!!document.querySelector(\'#draft\')"))');
  const opened = await call('task-owner', { action: 'open', endpoint, url: base + '/form' });
  mainTab = opened.details.tab;
  assert.equal(opened.details.exec, 'allowed');
  assert.notEqual(mainTab, sentinel);
  assert.equal(JSON.parse(text(opened).split('\n')[0]).url, base + '/form', 'the header names the page the tab shows');
  const denied = await tool.execute('unowned', { action: 'close', tab: sentinel }, undefined, undefined, owner('task-owner'));
  assert.equal(denied.isError, true);
  const removed = await tool.execute('old', { action: 'inspect', tab: mainTab }, undefined, undefined, owner('task-owner'));
  assert.match(text(removed), /inspect -> state/);


  const listing = text(await call('task-owner', { action: 'state', tab: mainTab }));
  assert.equal(JSON.parse(listing.split('\n')[0]).url, base + '/form');
  const name = nodeId(listing, 'textbox', 'Name'), save = nodeId(listing, 'button', 'Save');
  assert.ok(name && save, listing);
  const typed = await cell('task-owner', mainTab, `type(${name}, 'Pi browser harness')`);
  assert.match(typed.output, /\[ok\] type/, 'an acting cell appends its result');
  assert.equal((await cell('task-owner', mainTab, 'js("document.querySelector(\'#name\').value")')).output.trim(), "'Pi browser harness'", 'the last expression is echoed');
  const clicked = await cell('task-owner', mainTab, `click(${save})\nwait_for("Saved through browser")\njs("document.querySelector('#result').innerText")`);
  assert.match(clicked.output, /'Saved through browser: Pi browser harness'/);
  assert.equal(writes, 1, 'exactly one server-side write, no replay');


  await cell('task-owner', mainTab, 'kept = {"n": 41}');
  assert.equal((await cell('task-owner', mainTab, 'kept["n"] + 1')).output.trim(), '42');
  const otherTab = (await call('task-owner', { action: 'open', endpoint })).details.tab;
  const missing = await tool.execute('ns', { action: 'exec', tab: otherTab, code: 'kept' }, undefined, undefined, owner('task-owner'));
  assert.equal(missing.isError, true);
  assert.match(text(missing), /NameError/);
  await call('task-owner', { action: 'close', tab: otherTab });


  const seen = await cell('task-owner', mainTab, 'print([(r["method"], r["url"], r["status"]) for r in network(method="POST", urlContains="/save", status=200)])');
  assert.ok(seen.output.includes(`('POST', '${base}/save', 200)`), seen.output + (await cell('task-owner', mainTab, 'print(network())')).output);
  assert.equal((await cell('task-owner', mainTab, 'print(len(network(urlContains="/sentinel")))')).output.trim(), '0', 'network stays isolated to the owned tab');


  for (const code of ['import socket', 'cdp("Target.createTarget", url="about:blank")', 'cdp("Storage.getCookies")', 'cdp("Network.getAllCookies")', 'from browser_harness import helpers']) {
    const refused = await tool.execute('guard', { action: 'exec', tab: mainTab, code }, undefined, undefined, owner('task-owner'));
    assert.equal(refused.isError, true, code);
    assert.match(text(refused), /refused/i, code);
  }


  const started = Date.now();
  const dialog = await cell('task-owner', mainTab, `print(js("confirm('sure?')"))`);
  assert.match(dialog.output, /\[dialog confirm\] "sure\?" \(dismissed\)/);
  assert.match(dialog.output, /False/);
  assert.ok(Date.now() - started < 5000, `dialog resolved in ${Date.now() - started} ms`);
  const accepted = await cell('task-owner', mainTab, `dialog(accept=True)\nprint(js("confirm('go?')"))`);
  assert.match(accepted.output, /\(accepted\)/);
  assert.match(accepted.output, /True/);
  const alerted = await cell('task-owner', mainTab, `js("alert('hi')")`);
  assert.match(alerted.output, /\[dialog alert\] "hi" \(accepted\)/);


  const run = async (who: string, tab: string | undefined, expression: string) => JSON.parse((await cell(who, tab, jsonOf(expression))).output.trim());
  assert.match((await cell('task-owner', mainTab, `print(intercept(${rules()})["active"])`)).output, /True/);
  const duplicate = await tool.execute('duplicate-editor', { action: 'exec', tab: mainTab, code: `intercept(${rules()})` }, undefined, undefined, owner('task-owner'));
  assert.equal(duplicate.isError, true, 'cannot silently replace an active editor');
  assert.equal((await run('task-owner', mainTab, fetchCapture('/capture-other', 'GET'))).method, 'GET', 'method mismatch passes unchanged');
  assert.equal((await run('sentinel-owner', sentinel!, fetchCapture())).body, 'original', 'another tab is not intercepted');
  for (let i = 0; i < 2; i++) {
    assert.deepEqual(await run('task-owner', mainTab, fetchCapture()), { method: 'PUT', url: '/capture-edited', body: 'Edited á body', header: 'changed' }, 'server receives edits, including Unicode and header deletion');
  }
  assert.equal((await run('task-owner', mainTab, fetchCapture())).body, 'original', 'bounded rules do not keep mutating saves');
  const journal = JSON.parse((await cell('task-owner', mainTab, 'import json\nprint(json.dumps(intercept_status()))')).output.trim());
  assert.deepEqual(journal.matches, [2]);
  assert.ok(journal.events.every((event: any) => event.outcome === 'continued'));
  assert.ok(!JSON.stringify(journal).includes('fixture-secret') && !JSON.stringify(journal).includes('Edited á body'), 'no query/body values in the journal');
  assert.match((await cell('task-owner', mainTab, 'print(intercept_stop()["active"])')).output, /False/);
  await cell('task-owner', mainTab, `intercept([{"match": {"urlPattern": "${base}/capture*"}, "edit": {"url": "http://localhost:${port}/capture-leak"}}])`);
  assert.equal((await run('task-owner', mainTab, fetchCapture())).url, '/capture?token=fixture-secret', 'cross-origin edits are skipped');
  await cell('task-owner', mainTab, 'intercept_stop()');
  await cell('task-owner', mainTab, `intercept(${rules()})`);
  await cell('task-owner', mainTab, 'intercept_stop()');
  assert.equal((await run('task-owner', mainTab, fetchCapture())).body, 'original', 'stop releases an unexhausted editor');

  await cell('task-owner', mainTab, `intercept([{"match": {"urlPattern": "${base}/mock-ok*"}, "fulfill": {"status": 500, "contentType": "application/json", "headers": {"X-Mock": "stub-secret"}, "body": '{"error":"down"}'}, "maxMatches": 1}])`);
  assert.deepEqual(await run('sentinel-owner', sentinel!, `fetch('/mock-ok').then(r=>({status:r.status,body:r.json()})).then(async o=>({status:o.status,body:await o.body}))`), { status: 200, body: { ok: true } }, 'sentinel tab is unaffected by fulfill mock');
  const mocked = await run('task-owner', mainTab, `fetch('/mock-ok?token=fulfill-secret').then(async r=>({status:r.status,contentType:r.headers.get('content-type'),mock:r.headers.get('x-mock'),body:await r.json()}))`);
  assert.deepEqual(mocked, { status: 500, contentType: 'application/json', mock: 'stub-secret', body: { error: 'down' } });
  const fulfillJournal = JSON.parse((await cell('task-owner', mainTab, 'import json\nprint(json.dumps(intercept_status()))')).output.trim());
  assert.deepEqual(fulfillJournal.matches, [1]);
  assert.equal(fulfillJournal.events[0].outcome, 'fulfilled');
  assert.equal(fulfillJournal.events[0].action, 'fulfill');
  assert.equal(fulfillJournal.events[0].status, 500);
  assert.ok(!JSON.stringify(fulfillJournal).includes('fulfill-secret') && !JSON.stringify(fulfillJournal).includes('stub-secret') && !JSON.stringify(fulfillJournal).includes('down'), 'no fulfill query/header/body values in journal');
  assert.match((await cell('task-owner', mainTab, 'print(intercept_stop()["active"])')).output, /False/);

  await cell('task-owner', mainTab, `intercept([{"match": {"urlPattern": "${base}/mock-ok*"}, "abort": {"errorReason": "InternetDisconnected"}, "maxMatches": 1}])`);
  assert.deepEqual(await run('sentinel-owner', sentinel!, `fetch('/mock-ok').then(r=>({status:r.status,body:r.json()})).then(async o=>({status:o.status,body:await o.body}))`), { status: 200, body: { ok: true } }, 'sentinel tab is unaffected by abort rule');
  const aborted = await run('task-owner', mainTab, `fetch('/mock-ok?token=abort-secret').then(()=>({failed:false}),e=>({failed:true,name:e.name}))`);
  assert.deepEqual(aborted, { failed: true, name: 'TypeError' });
  const abortJournal = JSON.parse((await cell('task-owner', mainTab, 'import json\nprint(json.dumps(intercept_status()))')).output.trim());
  assert.deepEqual(abortJournal.matches, [1]);
  assert.equal(abortJournal.events[0].outcome, 'aborted');
  assert.equal(abortJournal.events[0].action, 'abort');
  assert.equal(abortJournal.events[0].errorReason, 'InternetDisconnected');
  assert.ok(!JSON.stringify(abortJournal).includes('abort-secret'), 'no abort query values in journal');
  assert.match((await cell('task-owner', mainTab, 'print(intercept_stop()["active"])')).output, /False/);


  const hung = await tool.execute('hang', { action: 'exec', tab: mainTab, code: 'while True:\n    pass', timeout: 1 }, undefined, undefined, owner('task-owner'));
  assert.equal(hung.isError, true);
  assert.equal((hung.details as any).status, 'outcome_uncertain');
  assert.match(text(hung), /REPL restarted, variables lost/);
  const lost = await tool.execute('lost', { action: 'exec', tab: mainTab, code: 'kept', timeout: 20 }, undefined, undefined, owner('task-owner'));
  assert.match(text(lost), /NameError/);
  assert.equal((await cell('task-owner', mainTab, 'js("document.querySelector(\'#result\').innerText")')).output.trim(), "'Saved through browser: Pi browser harness'", 'the tab survived the REPL restart');

  const traceStartRes = await cell('task-owner', mainTab, 'import json\nprint("TRACE_START:" + json.dumps(trace_start(reload=True, ignore_cache=True)))');
  const traceStartLine = traceStartRes.output.split('\n').find(line => line.startsWith('TRACE_START:'));
  assert.ok(traceStartLine, traceStartRes.output);
  assert.equal(JSON.parse(traceStartLine!.slice('TRACE_START:'.length)).active, true, 'trace_start activates dedicated WebSocket recorder');
  const concurrentDialog = await cell('task-owner', mainTab, 'print(js("confirm(\'during trace?\')"))');
  assert.match(concurrentDialog.output, /\[dialog confirm\] "during trace\?" \(dismissed\)/, 'dialogs keep working during active trace');
  const concurrentNet = await cell('task-owner', mainTab, 'js("fetch(\'/mock-ok\').then(r=>r.json())")\nprint(len(network(urlContains="/mock-ok")))');
  assert.ok(Number(concurrentNet.output.trim().split('\n').at(-1)) >= 1, 'network events keep working during active trace');
  const traceStopCell = await cell('task-owner', mainTab, 'import json\nres = trace_stop()\nprint("TRACE_JSON:" + json.dumps(res))');
  assert.match(traceStopCell.output, /\[trace\] .*\.json/, 'trace_stop prints saved trace path');
  const traceLine = traceStopCell.output.split('\n').find(line => line.startsWith('TRACE_JSON:'));
  assert.ok(traceLine, traceStopCell.output);
  const traceSummary = JSON.parse(traceLine!.slice('TRACE_JSON:'.length));
  assert.ok(traceSummary.sizeBytes > 0 && traceSummary.eventCount > 0, JSON.stringify(traceSummary));
  assert.ok(typeof traceSummary.durationMs === 'number' && traceSummary.durationMs > 0, JSON.stringify(traceSummary));
  assert.ok(traceSummary.webVitals && 'lcp_ms' in traceSummary.webVitals && 'fcp_ms' in traceSummary.webVitals && 'cls' in traceSummary.webVitals && 'inp_ms' in traceSummary.webVitals && 'ttfb_ms' in traceSummary.webVitals, JSON.stringify(traceSummary));
  assert.ok(traceSummary.longTasks && typeof traceSummary.longTasks.count === 'number', JSON.stringify(traceSummary));
  const traceIdle = await cell('task-owner', mainTab, 'import json\nprint(json.dumps(trace_status()))');
  assert.equal(JSON.parse(traceIdle.output.trim()).active, false);


  const owned = await crashController.execute({ action: 'open', endpoint, url: base + '/form' });
  assert.equal(owned.isError, false);
  crashTab = owned.value.tab;
  const crashCell = async (code: string) => {
    const result = await crashController.execute({ action: 'exec', tab: crashTab, code });
    assert.equal(result.isError, false, JSON.stringify(result.value));
    return result.value.output as string;
  };
  const crashFetch = async () => JSON.parse(await crashCell(jsonOf(fetchCapture())));
  await crashCell(`intercept(${rules()})`);
  assert.equal((await crashFetch()).body, 'Edited á body');
  const abort = new AbortController();
  const pending = crashController.execute({ action: 'exec', tab: crashTab, code: 'js("new Promise(()=>{})")', timeout: 60 }, abort.signal);
  const killTimer = setTimeout(() => abort.abort(), 700);
  const uncertain = await pending;
  clearTimeout(killTimer);
  assert.equal(uncertain.value.status, 'outcome_uncertain');
  assert.equal((await crashFetch()).body, 'original', 'worker death releases interception without replay or hung requests');
  assert.match(await crashCell('print(intercept_status()["active"])'), /False/);
  assert.equal(received.length, 9, 'every fixture fetch reaches the server exactly once, never replayed');
  // external: Ending the worker daemon also ends its CDP session; the tab and its page stay.
  await crashCell('js("window.kept = 7")');
  assert.deepEqual(await crashBridge.close(), { ended: 1, killed: 0 });
  const joined = await crashController.execute({ action: 'exec', tab: crashTab, code: 'js("window.kept")' });
  assert.equal(joined.value.output, '7\n', JSON.stringify(joined.value));
  assert.match(joined.value.note, /made again: same tab and page, variables lost/);
  assert.equal((await crashController.execute({ action: 'close', tab: crashTab })).isError, false);
  crashTab = undefined;

  const isoA1 = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'user-a' })).details.tab;
  const isoA2 = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'user-a' })).details.tab;
  const isoB = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'user-b' })).details.tab;
  await cell('task-owner', isoA1, `js("document.cookie='who=alice; path=/'; localStorage.setItem('who','alice')")`);
  await cell('task-owner', isoB, `js("document.cookie='who=bob; path=/'; localStorage.setItem('who','bob')")`);
  assert.deepEqual(await run('task-owner', isoA2, '({cookie:document.cookie,storage:localStorage.getItem("who")})'), { cookie: 'who=alice', storage: 'alice' }, 'two tabs in the same isolatedContext share cookies and localStorage');
  assert.deepEqual(await run('task-owner', isoB, '({cookie:document.cookie,storage:localStorage.getItem("who")})'), { cookie: 'who=bob', storage: 'bob' }, 'different isolatedContext names stay isolated');
  assert.deepEqual(await run('task-owner', mainTab, '({cookie:document.cookie,storage:localStorage.getItem("who")})'), { cookie: '', storage: null }, 'default context stays isolated from named contexts');
  await call('task-owner', { action: 'close', tab: isoA1 });
  assert.deepEqual(await run('task-owner', isoA2, '({cookie:document.cookie,storage:localStorage.getItem("who")})'), { cookie: 'who=alice', storage: 'alice' }, 'closing one of two tabs preserves shared context state');
  await call('task-owner', { action: 'close', tab: isoA2 });
  const isoAReopened = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'user-a' })).details.tab;
  assert.deepEqual(await run('task-owner', isoAReopened, '({cookie:document.cookie,storage:localStorage.getItem("who")})'), { cookie: '', storage: null }, 'reopening isolatedContext after closing its last tab starts clean');
  await call('task-owner', { action: 'close', tab: isoAReopened });
  await call('task-owner', { action: 'close', tab: isoB });

  const storageSrc = (await call('task-owner', { action: 'open', endpoint, url: base + '/auth-cookie', isolatedContext: 'storage-src' })).details.tab;
  const redactedCookies = JSON.parse((await cell('task-owner', storageSrc, 'import json\nprint(json.dumps(cookies()))')).output.trim());
  assert.equal(redactedCookies.length, 1);
  assert.equal(redactedCookies[0].name, 'sid');
  assert.equal(redactedCookies[0].value, '[redacted]');
  assert.equal(redactedCookies[0].httpOnly, true);
  const rawSid = JSON.parse((await cell('task-owner', storageSrc, 'import json\nprint(json.dumps(cookies(name="sid", redact=False)))')).output.trim());
  assert.equal(rawSid.value, 'secret-http-only');
  await cell('task-owner', storageSrc, 'cookie_set("custom_auth", "v42", http_only=True)\nlocal_storage_set("feature_x", "1")\nsession_storage_set("step", "2")');
  const echoedSrc = await run('task-owner', storageSrc, 'fetch("/echo-cookie").then(r=>r.json())');
  assert.match(echoedSrc.cookie, /sid=secret-http-only/);
  assert.match(echoedSrc.cookie, /custom_auth=v42/);
  const storageReads = JSON.parse((await cell('task-owner', storageSrc, 'import json\nprint(json.dumps({"lsBulk": local_storage(), "lsOne": local_storage("feature_x"), "ssOne": session_storage("step"), "ssMissing": session_storage("missing")}))')).output.trim());
  assert.deepEqual(storageReads, { lsBulk: { feature_x: '[redacted]' }, lsOne: '1', ssOne: '2', ssMissing: null });
  await cell('task-owner', storageSrc, 'session_storage_delete("step")\nsession_storage_clear()');
  const saveOut = await cell('task-owner', storageSrc, 'import json\nsaved = storage_state_save()\nprint("STATE_JSON:" + json.dumps(saved))');
  const stateLine = saveOut.output.split('\n').find(line => line.startsWith('STATE_JSON:'));
  assert.ok(stateLine, saveOut.output);
  const savedState = JSON.parse(stateLine!.slice('STATE_JSON:'.length));
  assert.equal(savedState.cookies, 2);
  assert.equal(savedState.localStorage, 1);
  if (process.platform !== 'win32') {
    assert.equal(statSync(savedState.path).mode & 0o777, 0o600, 'storage state snapshot has 0600 permissions');
  }
  await call('task-owner', { action: 'close', tab: storageSrc });

  const storageDst = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'storage-dst' })).details.tab;
  const loadOut = JSON.parse((await cell('task-owner', storageDst, `import json\nprint(json.dumps(storage_state_load(${JSON.stringify(savedState.path)}, clear=True)))`)).output.trim());
  assert.equal(loadOut.cookiesRestored, 2);
  assert.equal(loadOut.localStorageRestored, 1);
  const echoedDst = await run('task-owner', storageDst, 'fetch("/echo-cookie").then(r=>r.json())');
  assert.match(echoedDst.cookie, /sid=secret-http-only/);
  assert.match(echoedDst.cookie, /custom_auth=v42/);
  assert.equal((await cell('task-owner', storageDst, 'local_storage("feature_x")')).output.trim(), "'1'");
  await cell('task-owner', storageDst, 'cookie_delete("custom_auth")\ncookie_clear()\nlocal_storage_clear()');
  assert.equal((await cell('task-owner', storageDst, 'len(cookies())')).output.trim(), '0');
  await call('task-owner', { action: 'close', tab: storageDst });

  const popupHost = (await call('task-owner', { action: 'open', endpoint, url: base + '/popup-host', isolatedContext: 'popup-iso' })).details.tab;
  const hostState = text(await call('task-owner', { action: 'state', tab: popupHost }));
  const openPopBtn = nodeId(hostState, 'button', 'Open popup');
  const blankLink = nodeId(hostState, 'link', 'Open blank');
  assert.ok(openPopBtn && blankLink, hostState);

  const popReply = await call('task-owner', { action: 'exec', tab: popupHost, code: `click(${openPopBtn})` });
  assert.ok(Array.isArray(popReply.details.adoptedTabs) && popReply.details.adoptedTabs.length === 1, JSON.stringify(popReply.details));
  const childTab = popReply.details.adoptedTabs[0].tab as string;
  assert.equal(popReply.details.adoptedTabs[0].opener, popupHost);
  assert.equal(existsSync(join(home, 'tabs', `${childTab}.json`)), true, 'adopted child tab is recorded in TabRecord');

  const statusWithChild = await call('task-owner', { action: 'status' });
  assert.ok(statusWithChild.details.tabs.includes(childTab));
  assert.equal(statusWithChild.details.tabs.includes(sentinel), false, 'sentinel tab stays excluded from status');
  assert.ok(statusWithChild.details.childTabs.some((c: any) => c.tab === childTab && c.opener === popupHost));

  await cell('task-owner', childTab, 'wait_for("Loaded true")');
  const childNet = await cell('task-owner', childTab, 'print(len(network(urlContains="/popup-api")))');
  assert.ok(Number(childNet.output.trim().split('\n').at(-1)) >= 1, 'child tab captured initial network request');
  const childDialog = await cell('task-owner', childTab, 'print(js("confirm(\'child dialog?\')"))');
  assert.match(childDialog.output, /\[dialog confirm\] "child dialog\?" \(dismissed\)/);
  const childShot = await call('task-owner', { action: 'screenshot', tab: childTab });
  assert.ok(childShot.content.some((block: any) => block.type === 'image'));

  const childState = text(await call('task-owner', { action: 'state', tab: childTab }));
  const nestedBtn = nodeId(childState, 'button', 'Open nested');
  const selfCloseBtn = nodeId(childState, 'button', 'Finish');
  assert.ok(nestedBtn && selfCloseBtn, childState);

  const nestedReply = await call('task-owner', { action: 'exec', tab: childTab, code: `click(${nestedBtn})` });
  assert.ok(Array.isArray(nestedReply.details.adoptedTabs) && nestedReply.details.adoptedTabs.length === 1, JSON.stringify(nestedReply.details));
  const grandTab = nestedReply.details.adoptedTabs[0].tab as string;
  assert.equal(nestedReply.details.adoptedTabs[0].opener, childTab);
  const grandState = text(await call('task-owner', { action: 'state', tab: grandTab }));
  const closeGrandBtn = nodeId(grandState, 'button', 'Close nested');
  assert.ok(closeGrandBtn, grandState);
  await call('task-owner', { action: 'exec', tab: grandTab, code: `click(${closeGrandBtn})` });
  assert.equal((await call('task-owner', { action: 'status' })).details.tabs.includes(grandTab), false, 'self-closed nested popup removed from status');

  const blankReply = await call('task-owner', { action: 'exec', tab: popupHost, code: `click(${blankLink})` });
  assert.ok(Array.isArray(blankReply.details.adoptedTabs) && blankReply.details.adoptedTabs.length === 1, JSON.stringify(blankReply.details));
  const blankTab = blankReply.details.adoptedTabs[0].tab as string;
  await cell('task-owner', blankTab, 'wait_for("Blank target")');
  const withBlank = await pageCount();
  await cell('task-owner', blankTab, `js("setTimeout(() => window.close(), 300)")`);
  await pagesDownTo(withBlank - 1);
  assert.equal((await call('task-owner', { action: 'status' })).details.tabs.includes(blankTab), false, 'a popup that closed between calls leaves status');

  await cell('task-owner', popupHost, `js("document.cookie='iso=popup-check; path=/'")`);
  assert.match((await cell('task-owner', childTab, 'print(js("document.cookie"))')).output, /iso=popup-check/, 'adopted child shares parent isolatedContext');
  await call('task-owner', { action: 'close', tab: childTab });
  await call('task-owner', { action: 'close', tab: popupHost });
  const isoPopupReopened = (await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'popup-iso' })).details.tab;
  assert.equal((await cell('task-owner', isoPopupReopened, 'print(repr(js("document.cookie")))')).output.trim(), "''", 'isolatedContext disposed cleanly after parent and adopted child closed');
  await call('task-owner', { action: 'close', tab: isoPopupReopened });

  const openSwept = async () => {
    const reply = await crashController.execute({ action: 'open', endpoint, url: base + '/form', isolatedContext: 'swept' });
    assert.equal(reply.isError, false, JSON.stringify(reply.value));
    crashTab = reply.value.tab!;
    return crashController.contextOf(crashTab!)!;
  };
  const context = await openSwept();
  assert.equal(await crashCell('print(resize()["width"] == js("Math.round(visualViewport.width)"))'), 'True\n');
  const red = 'width:100px;height:50px;background:rgb(255,0,0);border:0;padding:0;margin:0;display:block;color:transparent';
  const button = (name: string) => `<body style=margin:7px><button style="${red}">${name}</button>`;
  const framed = createServer((req, res) => { res.setHeader('Content-Type', 'text/html'); res.end(button('Far')); });
  await new Promise<void>(resolve => framed.listen(0, resolve));
  const farPort = (framed.address() as any).port;
  const html = `<div style=height:1500px></div><div id=plain style="${red}"></div>`
    + `<div style="height:100px;width:200px;overflow:auto;transform:scale(0.5);transform-origin:0 0"><div style=height:900px></div><div id=inpanel style="${red}"></div></div>`
    + `<iframe srcdoc='${button('Near')}'></iframe><iframe src="http://127.0.0.1:${farPort}/"></iframe><iframe src="http://localhost:${farPort}/"></iframe><div style=height:1500px></div>`;
  await crashCell(`js(${JSON.stringify(`document.body.innerHTML = ${JSON.stringify(html)}`)})\nimport time\ntime.sleep(1)`);
  const look = `import base64\ndef look(**target):\n    data = base64.b64encode(open(screenshot(format="png", **target), "rb").read()).decode()\n    print(js("(async () => { const i = new Image(); i.src = 'data:image/png;base64," + data + "'; await i.decode(); const c = new OffscreenCanvas(i.width, i.height).getContext('2d'); c.drawImage(i, 0, 0); return [i.width, i.height, ...[[1, 1], [i.width - 2, i.height - 2]].map(([x, y]) => c.getImageData(x, y, 1, 1).data[0] + '/' + c.getImageData(x, y, 1, 1).data[1])].join() })()"))`;
  await crashCell(look);
  assert.match(await crashCell('look(selector="#plain")'), /^100,50,255\/0,255\/0$/m, 'a plain element');
  assert.match(await crashCell('look(selector="#inpanel")'), /^50,25,255\/0,255\/0$/m, 'an element in a scaled panel');
  const framedState = await crashCell('print(state(max=8000))');
  const farIds = [...framedState.matchAll(/\[(\d+)\] button "Far"/g)].map(m => Number(m[1]));
  assert.equal(farIds.length, 2, 'both same-site and cross-site frames expose their button with distinct ids');
  assert.notEqual(farIds[0], farIds[1], 'cross-site frame id does not collide with same-site frame id');
  const nearId = nodeId(framedState, 'button', 'Near');
  assert.ok(nearId, framedState);
  assert.match(await crashCell(`look(id=${nearId})`), /^100,50,255\/0,255\/0$/m, 'an element in the Near iframe');
  for (const [index, id] of farIds.entries()) {
    assert.match(await crashCell(`look(id=${id})`), /^100,50,255\/0,255\/0$/m, `an element in Far iframe #${index + 1}`);
  }
  framed.closeAllConnections();
  framed.close();
  await crashCell('screenshot(selector="#plain")');
  const clear = await crashCell('import base64\np = screenshot(omit_background=True)\nprint(p[-4:], js("(async () => { const i = new Image(); i.src = \'data:image/png;base64," + base64.b64encode(open(p, \'rb\').read()).decode() + "\'; await i.decode(); const c = new OffscreenCanvas(i.width, i.height).getContext(\'2d\'); c.drawImage(i, 0, 0); return c.getImageData(1, 1, 1, 1).data[3] })()"))');
  assert.match(clear, /^\.png 0$/m, 'omit_background alone gives a PNG with a transparent corner');

  const bands = '<div style="height:1500px;background:rgb(255,0,0)"></div><div style="height:1500px;background:rgb(0,0,255)"></div>';
  await crashCell(`js(${JSON.stringify(`document.body.style.margin = '0'; document.body.innerHTML = ${JSON.stringify(bands)}; window.scrollTo(0, 1600)`)})`);
  const scrolledReplRgb = await crashCell('import base64\np = screenshot(format="png")\ndata = base64.b64encode(open(p, "rb").read()).decode()\nprint(js("(async () => { const i = new Image(); i.src = \'data:image/png;base64," + data + "\'; await i.decode(); const c = new OffscreenCanvas(i.width, i.height).getContext(\'2d\'); c.drawImage(i, 0, 0); const d = c.getImageData(Math.floor(i.width / 2), Math.floor(i.height / 2), 1, 1).data; return [d[0], d[1], d[2]].join(\'/\'); })()"))');
  assert.match(scrolledReplRgb, /^0\/0\/255$/m, 'scrolled REPL viewport screenshot renders the scrolled blue band instead of white');
  const scrolledAction = await crashController.execute({ action: 'screenshot', tab: crashTab });
  assert.equal(scrolledAction.isError, false, JSON.stringify(scrolledAction.value));
  assert.ok(scrolledAction.image);
  const scrolledActionRgb = await crashCell(`print(js(${JSON.stringify(`(async () => { const i = new Image(); i.src = 'data:image/jpeg;base64,${scrolledAction.image}'; await i.decode(); const c = new OffscreenCanvas(i.width, i.height).getContext('2d'); c.drawImage(i, 0, 0); const d = c.getImageData(Math.floor(i.width / 2), Math.floor(i.height / 2), 1, 1).data; return [d[0], d[1], d[2]].join('/'); })()`)}))`);
  const [r, g, b] = scrolledActionRgb.trim().split('\n').at(-1)!.split('/').map(Number);
  assert.ok(r < 20 && g < 20 && b > 235, `scrolled tool viewport screenshot renders the scrolled blue band, got ${r}/${g}/${b}`);

  const openPopup = async () => {
    const reply = await crashController.execute({ action: 'open', endpoint, url: base + '/form', isolatedContext: 'popup' });
    assert.equal(reply.isError, false, JSON.stringify(reply.value));
    crashTab = reply.value.tab!;
  };
  const sweptTab = crashTab!;
  await openPopup();
  const pagesBefore = await pageCount();
  await crashCell(`cdp('Runtime.evaluate', userGesture=True, expression="document.cookie='who=carol; path=/'; window.open('/form').eval('setTimeout(() => close(), 2000)')")`);
  assert.equal(await pageCount(), pagesBefore + 1, 'the pop-up opened');
  assert.equal((await crashController.execute({ action: 'close', tab: crashTab })).isError, false);
  await pagesDownTo(pagesBefore - 1);
  assert.equal(await pageCount(), pagesBefore - 1, 'the tab was closed and the pop-up closed itself');
  await openPopup();
  assert.equal(await crashCell('print(repr(js("document.cookie")))'), "''\n", 'a context left with no page is not reused');
  assert.equal((await crashController.execute({ action: 'close', tab: crashTab })).isError, false);
  crashTab = sweptTab;

  const record = new TabRecord(join(home, 'swept-tabs'));
  record.opened(crashTab!, { endpoint, url: base + '/form', context });
  assert.deepEqual(await record.closeUnused(Date.now() + CLOSE_AFTER_MS + 1000), [crashTab]);
  assert.notEqual(await openSwept(), context, 'the daily cleanup disposed the context its tab left empty');
  assert.equal((await crashController.execute({ action: 'close', tab: crashTab })).isError, false);
  crashTab = undefined;

  const permOpen = await call('task-owner', { action: 'open', endpoint, url: base + '/form', isolatedContext: 'perms' });
  const permTab = permOpen.details.tab;
  try {
    await cell('task-owner', permTab, 'emulate(geolocation={"latitude": 37.77, "longitude": -122.42})');
    const geoJson = await cell(
      'task-owner',
      permTab,
      'import json\nprint(json.dumps(js("new Promise((resolve, reject) => navigator.geolocation.getCurrentPosition(p => resolve({lat: p.coords.latitude, lon: p.coords.longitude}), e => reject(new Error(e.message))))")))',
    );
    const coords = JSON.parse(geoJson.output.trim().split('\n').at(-1)!);
    assert.equal(coords.lat, 37.77);
    assert.equal(coords.lon, -122.42);
    const geoState = JSON.parse((await cell(
      'task-owner',
      permTab,
      'import json\nprint(json.dumps(js("navigator.permissions.query({name:\'geolocation\'}).then(x => x.state)")))',
    )).output.trim().split('\n').at(-1)!);
    assert.equal(geoState, 'granted');
    await cell('task-owner', permTab, `grant_permissions(["clipboard-read", "clipboard-write", "notifications"], origin=${JSON.stringify(base)})`);
    const permStatesAfterGrant = JSON.parse((await cell(
      'task-owner',
      permTab,
      'import json\nprint(json.dumps(js("Promise.all([navigator.permissions.query({name:\'clipboard-read\'}), navigator.permissions.query({name:\'notifications\'})]).then(r => r.map(x => x.state))")))',
    )).output.trim().split('\n').at(-1)!);
    assert.deepEqual(permStatesAfterGrant, ['granted', 'granted']);
    const clipboardRoundtrip = JSON.parse((await cell(
      'task-owner',
      permTab,
      'import json\nprint(json.dumps(js("navigator.clipboard.writeText(\'harness-clip\').then(() => navigator.clipboard.readText())")))',
    )).output.trim().split('\n').at(-1)!);
    assert.equal(clipboardRoundtrip, 'harness-clip');
    await cell('task-owner', permTab, 'clear_permissions()');
    const notifStateAfterClear = JSON.parse((await cell(
      'task-owner',
      permTab,
      'import json\nprint(json.dumps(js("navigator.permissions.query({name:\'notifications\'}).then(x => x.state)")))',
    )).output.trim().split('\n').at(-1)!);
    assert.notEqual(notifStateAfterClear, 'granted');
  } finally {
    await call('task-owner', { action: 'close', tab: permTab });
  }

  const image = await call('task-owner', { action: 'screenshot', tab: mainTab });
  const jpeg = image.content.find((block: any) => block.type === 'image');
  assert.ok(jpeg && jpeg.type === 'image');
  assert.equal(jpeg.mimeType, 'image/jpeg');
  const bytes = Buffer.from(jpeg.data, 'base64');
  assert.equal(bytes.subarray(0, 3).toString('hex'), 'ffd8ff');
  writeFileSync(join(output, 'visible-result.jpg'), bytes);
  const unchanged = await run('sentinel-owner', sentinel!, '({title:document.title,url:location.href,draft:document.querySelector("#draft").value})');
  assert.deepEqual(unchanged, { title: 'Sentinel untouched', url: base + '/sentinel', draft: 'unsaved sentinel draft' });
  Object.assign(observations, { status: 'verified', mainTab, sentinel, serverWrites: writes, screenshotBytes: bytes.length, sentinelUnchanged: true, unownedCloseRefused: true,
    repl: { namespacePersists: true, perTab: true, guard: true, dialogs: true, deadlineRestart: true },
    interception: { methodHeaderBodyUrlEdits: true, fulfillMock500: true, abortRequest: true, boundedMatches: true, redactedJournal: true, crossOriginRefused: true, stop: true, eof: true, workerLoss: true, serverRequests: received.length },
    tracing: { eventCount: traceSummary.eventCount, sizeBytes: traceSummary.sizeBytes, durationMs: traceSummary.durationMs, webVitals: traceSummary.webVitals, longTasks: traceSummary.longTasks.count } });
} catch (error) {
  primary = error;
  observations.status = "failed";
  observations.failure = String(error);
} finally {
  const failures: string[] = [];
  for (const [who, tab] of [['task-owner', mainTab], ['sentinel-owner', sentinel]]) {
    if (tab) {
      try { await call(who!, { action: 'close', tab }); }
      catch (error) { failures.push(String(error)); }
    }
  }
  if (crashTab) {
    try { assert.equal((await crashController.execute({ action: 'close', tab: crashTab })).isError, false); }
    catch (error) { failures.push('crash fixture tab: ' + error); }
  }
  try { await crashBridge.close(); }
  catch (error) { failures.push('crash fixture worker: ' + error); }
  try { await shutdown?.(); }
  catch (error) { failures.push('session shutdown: ' + error); }
  try { observations.browserCleanup = JSON.parse(execFileSync(process.execPath, ['scripts/browser.mjs', 'stop'], { encoding: 'utf8', env: process.env })); }
  catch (error) { failures.push('browser cleanup: ' + error); }
  cleanup();
  await new Promise<void>(resolve => app.close(() => resolve()));
  observations.cleanupFailures = failures;
  writeFileSync(join(output, 'receipt.json'), JSON.stringify(observations, null, 2));
  if (primary) throw new AggregateError([primary, ...failures], 'Browser flow failed; original and cleanup evidence retained in ' + output);
  assert.deepEqual(failures, [], 'owned resource cleanup');
}
console.log(JSON.stringify({ output, ...observations }));
