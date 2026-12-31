import assert from 'node:assert/strict';
import { after, before, describe, test } from 'node:test';
import { execFileSync } from 'node:child_process';
import { copyFileSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { BridgeSession } from '../src/bridge-worker.ts';
import { Controller } from '../src/controller.ts';

function nodeId(listing, role, name) {
  const match = new RegExp(`\\[(\\d+)\\] ${role} "${name}"`).exec(listing);
  return match ? Number(match[1]) : null;
}

describe('Transparent OOPIF auto-attach and unified frame routing', () => {
  let home;
  let env;
  let mainServer;
  let childServer;
  let nestedServer;
  let mainBase;
  let childBase;
  let nestedBase;
  let endpoint;
  let bridge;
  let controller;
  let uploadFile;
  const tabs = [];

  async function execCell(tab, code, timeout = 30) {
    const result = await controller.execute({ action: 'exec', tab, code, timeout });
    assert.equal(result.isError, false, JSON.stringify(result.value));
    assert.equal(result.value.status, 'ok', JSON.stringify(result.value));
    return result.value.output;
  }

  before(async () => {
    home = mkdtempSync(join(tmpdir(), 'pi-browser-oopif-'));
    uploadFile = join(home, 'receipt.txt');
    writeFileSync(uploadFile, 'oopif upload payload', 'utf8');
    env = {
      ...process.env,
      PI_BROWSER_HARNESS_HOME: home,
      PI_BROWSER_HARNESS_PROFILE: undefined,
      PI_BROWSER_HARNESS_PROXY: undefined,
    };

    nestedServer = createServer((req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.end(`<!doctype html>
<html>
<body style="margin:8px;font-family:sans-serif;background:#fefce8">
  <h2>Nested Widget</h2>
  <p>Nested visible note</p>
  <p style="opacity:0">Nested hidden secret</p>
  <button id="nested-btn" onclick="document.getElementById('nested-status').textContent='Nested clicked'">Nested Action</button>
  <p id="nested-status">Nested idle</p>
</body>
</html>`);
    });
    await new Promise(resolve => nestedServer.listen(0, '127.0.0.1', resolve));
    nestedBase = `http://127.0.0.1:${nestedServer.address().port}`;

    childServer = createServer((req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      if (req.url === '/async-wait') {
        res.end(`<!doctype html>
<html>
<body style="margin:10px;font-family:sans-serif;background:#eff6ff">
  <h2>Async Frame</h2>
  <p id="async-banner">Iframe initial</p>
  <button id="show-spinner" onclick="setTimeout(() => { document.getElementById('async-banner').textContent = 'Iframe loading...'; }, 250)">Show Spinner</button>
  <button id="clear-spinner" onclick="setTimeout(() => { document.getElementById('async-banner').textContent = 'Iframe complete'; }, 250)">Clear Spinner</button>
</body>
</html>`);
        return;
      }
      res.end(`<!doctype html>
<html>
<body style="margin:10px;font-family:sans-serif;background:#f0fdf4">
  <h2>Payment Frame</h2>
  <p>Direct iframe visible copy</p>
  <p style="opacity:0">Direct hidden banner</p>
  <div style="height:260px"></div>
  <label>Cardholder <input id="cardholder" aria-label="Cardholder" type="text"></label>
  <button id="pay" onclick="document.getElementById('pay-status').textContent='Paid by ' + document.getElementById('cardholder').value">Pay Now</button>
  <p id="pay-status">Awaiting payment</p>
  <label>Receipt <input id="receipt" aria-label="Receipt" type="file" onchange="document.getElementById('file-status').textContent='Uploaded ' + (this.files[0] ? this.files[0].name : 'none')"></label>
  <p id="file-status">No file</p>
  <button id="swatch" style="width:90px;height:40px;background:rgb(16,185,129);border:0;padding:0;margin:0;display:block;color:transparent">Emerald Swatch</button>
  <iframe id="nested-frame" src="${nestedBase}/nested" style="width:320px;height:180px;border:4px solid #ca8a04;padding:6px;transform:scale(0.5);transform-origin:top left"></iframe>
</body>
</html>`);
    });
    await new Promise(resolve => childServer.listen(0, '127.0.0.1', resolve));
    childBase = `http://localhost:${childServer.address().port}`;

    mainServer = createServer((req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      if (req.url === '/async-host') {
        res.end(`<!doctype html>
<html>
<head><meta charset="utf-8"><title>Async Wait Host</title></head>
<body style="margin:16px;font-family:sans-serif">
  <h1>Async Wait Host</h1>
  <iframe id="async-frame" src="${childBase}/async-wait" style="width:420px;height:220px;border:2px solid #2563eb"></iframe>
</body>
</html>`);
        return;
      }
      res.end(`<!doctype html>
<html>
<head><meta charset="utf-8"><title>Checkout Host</title></head>
<body style="margin:16px;font-family:sans-serif">
  <h1>Checkout Host</h1>
  <button id="host-btn" onclick="document.getElementById('host-status').textContent='Host clicked'">Host Action</button>
  <p id="host-status">Host ready</p>
  <div style="height:900px"></div>
  <iframe id="pay-frame" src="${childBase}/pay" style="width:460px;height:360px;border:12px solid #2563eb;padding:16px;background:#dbeafe"></iframe>
  <div style="height:400px"></div>
</body>
</html>`);
    });
    await new Promise(resolve => mainServer.listen(0, '127.0.0.1', resolve));
    mainBase = `http://127.0.0.1:${mainServer.address().port}`;

    const launched = JSON.parse(
      execFileSync(process.execPath, ['scripts/browser.mjs', 'start', '--headless'], { encoding: 'utf8', env }),
    );
    endpoint = launched.endpoint;
    const prevHome = process.env.PI_BROWSER_HARNESS_HOME;
    process.env.PI_BROWSER_HARNESS_HOME = home;
    bridge = new BridgeSession();
    controller = new Controller((request, signal) => bridge.send(request, signal));
    if (prevHome === undefined) delete process.env.PI_BROWSER_HARNESS_HOME;
    else process.env.PI_BROWSER_HARNESS_HOME = prevHome;
  });

  after(async () => {
    for (const tab of tabs) {
      try { await controller.execute({ action: 'close', tab }); } catch {}
    }
    try { await bridge?.close(); } catch {}
    try { execFileSync(process.execPath, ['scripts/browser.mjs', 'stop'], { encoding: 'utf8', env }); } catch {}
    await new Promise(resolve => mainServer?.close(() => resolve()));
    await new Promise(resolve => childServer?.close(() => resolve()));
    await new Promise(resolve => nestedServer?.close(() => resolve()));
    try { rmSync(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }); } catch {}
  });

  test('state, find, type, click, upload, screenshot, page changed, and detach work across direct and nested cross-origin iframes', async () => {
    const opened = await controller.execute({ action: 'open', endpoint, url: `${mainBase}/` });
    assert.equal(opened.isError, false, JSON.stringify(opened.value));
    const tab = opened.value.tab;
    tabs.push(tab);

    const listing = await execCell(tab, 'print(state(max=12000))');
    assert.match(listing, /--- frame http:\/\/localhost:\d+\/pay ---/);
    assert.match(listing, /--- frame http:\/\/127\.0\.0\.1:\d+\/nested ---/);
    assert.match(listing, /Direct iframe visible copy/);
    assert.match(listing, /Nested visible note/);
    assert.doesNotMatch(listing, /Direct hidden banner/);
    assert.doesNotMatch(listing, /Nested hidden secret/);

    const foundDirect = await execCell(tab, 'print(find("Cardholder"))');
    assert.match(foundDirect, /textbox "Cardholder"/);
    const foundNested = await execCell(tab, 'print(find("Nested Action"))');
    assert.match(foundNested, /button "Nested Action"/);

    const hostBtnId = nodeId(listing, 'button', 'Host Action');
    const cardholderId = nodeId(listing, 'textbox', 'Cardholder');
    const payBtnId = nodeId(listing, 'button', 'Pay Now');
    const receiptId = nodeId(listing, 'file', 'Receipt') ?? nodeId(listing, 'button', 'Receipt');
    const swatchId = nodeId(listing, 'button', 'Emerald Swatch');
    const nestedBtnId = nodeId(listing, 'button', 'Nested Action');

    assert.ok(hostBtnId && cardholderId && payBtnId && receiptId && swatchId && nestedBtnId, listing);
    assert.equal(new Set([hostBtnId, cardholderId, payBtnId, receiptId, swatchId, nestedBtnId]).size, 6);

    const typed = await execCell(tab, `type(${cardholderId}, "Ada Lovelace")`);
    assert.match(typed, /\[ok\] type .* -> page changed/);

    const paid = await execCell(tab, `click(${payBtnId})`);
    assert.match(paid, /\[ok\] click .* -> page changed/);
    assert.match(paid, /Paid by Ada Lovelace/);

    const uploaded = await execCell(tab, `upload(${receiptId}, ${JSON.stringify(uploadFile)})`);
    assert.match(uploaded, /\[ok\] upload/);
    assert.match(uploaded, /Uploaded receipt\.txt/);

    const nestedClicked = await execCell(tab, `click(${nestedBtnId})`);
    assert.match(nestedClicked, /\[ok\] click .* -> page changed/);
    assert.match(nestedClicked, /Nested clicked/);

    const swatchCheck = await execCell(
      tab,
      `import base64
p = screenshot(id=${swatchId}, format="png")
data = base64.b64encode(open(p, "rb").read()).decode()
print("SHOT_PATH:" + p)
print(js("(async () => { const i = new Image(); i.src = 'data:image/png;base64," + data + "'; await i.decode(); const c = new OffscreenCanvas(i.width, i.height).getContext('2d'); c.drawImage(i, 0, 0); return [i.width, i.height, ...[[2, 2], [i.width - 3, i.height - 3]].map(([x, y]) => c.getImageData(x, y, 1, 1).data.slice(0, 3).join('/'))].join(); })()"))`,
    );
    assert.match(swatchCheck, /^90,40,16\/185\/129,16\/185\/129$/m, swatchCheck);

    if (process.env.PI_OOPIF_SCREENSHOT_OUT) {
      const shotLine = swatchCheck.split('\n').find(line => line.startsWith('SHOT_PATH:'));
      if (shotLine) copyFileSync(shotLine.slice('SHOT_PATH:'.length).trim(), process.env.PI_OOPIF_SCREENSHOT_OUT);
    }

    const afterRemove = await execCell(
      tab,
      'js("document.getElementById(\'pay-frame\').remove()")\nprint(state(max=12000))',
    );
    assert.doesNotMatch(afterRemove, /Direct iframe visible copy/);
    assert.doesNotMatch(afterRemove, /Nested visible note/);
    assert.match(afterRemove, /button "Host Action"/);
  });

  test('visible and wait_for detect text appearing and disappearing inside a cross-origin iframe', async () => {
    const opened = await controller.execute({ action: 'open', endpoint, url: `${mainBase}/async-host` });
    assert.equal(opened.isError, false, JSON.stringify(opened.value));
    const tab = opened.value.tab;
    tabs.push(tab);

    const listing = await execCell(tab, 'print(state(max=12000))');
    const showBtnId = nodeId(listing, 'button', 'Show Spinner');
    const clearBtnId = nodeId(listing, 'button', 'Clear Spinner');
    assert.ok(showBtnId && clearBtnId, listing);

    const initialCheck = await execCell(
      tab,
      'assert visible("Iframe initial") is True\nassert visible("Iframe loading...") is False\nassert visible("Iframe complete") is False\n"ok"',
    );
    assert.match(initialCheck, /'ok'/);

    const appearCheck = await execCell(
      tab,
      `click(${showBtnId})\nassert wait_for("Iframe loading...", timeout=5) is True\nassert visible("Iframe loading...") is True\n"appeared"`,
    );
    assert.match(appearCheck, /'appeared'/);

    const disappearCheck = await execCell(
      tab,
      `click(${clearBtnId})\nassert wait_for("Iframe loading...", timeout=5, gone=True) is True\nassert wait_for("Iframe complete", timeout=5) is True\nassert visible("Iframe loading...") is False\nassert visible("Iframe complete") is True\n"gone"`,
    );
    assert.match(disappearCheck, /'gone'/);
  });
});
