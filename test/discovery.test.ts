import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { load } from './loader.ts';

test('fresh Pi settings discover the packaged tool/skill and execute native read-only status', async () => {
  const { tool, cleanup } = await load();
  try {
    const result = await tool.execute('status', {}, undefined, undefined, { sessionManager: { getSessionId: () => 'fresh-browser' } } as any);
    assert.equal(result.isError, false);
    assert.deepEqual((result.details as any).tabs, []);
    assert.match((result.details as any).version, /^browser-harness \d+\.\d+/);
  } finally { cleanup(); }
});

test('the tool definition stays compact: seven actions, one cell field, at most 1600 characters of description and schema', async () => {
  const { tool, cleanup } = await load();
  try {
    const schema = tool.parameters as any;
    const size = tool.description.length + JSON.stringify(schema).length;
    assert.ok(size <= 1600, `definition is ${size} characters`);
    assert.deepEqual(schema.properties.action.enum, ['status', 'open', 'exec', 'state', 'screenshot', 'close', 'read']);
    for (const gone of ['expression', 'node', 'text', 'filter', 'rules']) assert.equal(schema.properties[gone], undefined, gone);
    assert.ok(schema.properties.code && schema.properties.timeout);
    assert.equal(schema.properties.viewport.type, 'object');
    assert.equal(schema.properties.viewport.additionalProperties, false);
    assert.deepEqual(schema.properties.viewport.required, ['width', 'height']);
    assert.equal(schema.properties.viewport.properties.width.type, 'integer');
    assert.equal(schema.properties.viewport.properties.height.type, 'integer');
    assert.equal(schema.properties.viewport.properties.deviceScaleFactor.type, 'number');
    assert.equal(schema.properties.viewport.properties.mobile.type, 'boolean');
  } finally { cleanup(); }
});

test('a tool result is a JSON header line followed by the details, and a removed action names its replacement', async () => {
  const { tool, cleanup } = await load();
  try {
    const ctx = { sessionManager: { getSessionId: () => 'header-browser' } } as any;
    const status = await tool.execute('status', {}, undefined, undefined, ctx);
    const text = (status.content[0] as { text: string }).text;
    assert.deepEqual(JSON.parse(text.split('\n')[0]), { status: 'ok' });
    const old = await tool.execute('old', { action: 'inspect', tab: 'x' } as any, undefined, undefined, ctx);
    assert.equal(old.isError, true);
    const message = (old.content[0] as { text: string }).text;
    assert.equal(JSON.parse(message.split('\n')[0]).status, 'invalid_input');
    assert.match(message, /inspect -> state; click\/type\/evaluate\/navigate -> exec/);
  } finally { cleanup(); }
});

test('tool description, schema defaults, and migration hints stay aligned with python/repl.py cell helpers', async () => {
  const { tool, cleanup } = await load();
  try {
    const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');
    const replSource = read('../python/repl.py');
    const indexSource = read('../src/index.ts');
    const controllerSource = read('../src/controller.ts');
    const namespaceBlock = replSource.match(/return\s*\{"__name__":\s*"__cell__"[\s\S]*?\}/);
    assert.ok(namespaceBlock, 'python/repl.py should return the __cell__ namespace dict');
    const nonHelpers = new Set(['__name__', '__builtins__', '__bu_echo', '__bu_state', 'json', 're', 'time', 'math']);
    const exposedHelpers = [...namespaceBlock[0].matchAll(/"([a-zA-Z0-9_]+)":/g)]
      .map(match => match[1])
      .filter(name => !nonHelpers.has(name));
    assert.ok(exposedHelpers.length >= 15, `expected cell helpers, found ${exposedHelpers.length}`);
    for (const helper of exposedHelpers) {
      assert.ok(tool.description.includes(`${helper}(`), `tool.description is missing cell helper ${helper}()`);
    }
    for (const required of ['webmcp_tools()', 'webmcp_call(name, args)', 'intercept_status()', 'intercept_stop()', 'network(**criteria)']) {
      assert.ok(tool.description.includes(required), `tool.description must mention ${required}`);
    }
    assert.equal(indexSource.includes('network(filter)'), false, 'src/index.ts must not mention network(filter)');
    assert.equal(controllerSource.includes('network(filter)'), false, 'src/controller.ts must not mention network(filter)');
    assert.equal(tool.description.includes('network(filter)'), false, 'tool.description must not mention network(filter)');

    const schema = tool.parameters as any;
    const size = tool.description.length + JSON.stringify(schema).length;
    assert.ok(size <= 1600, `definition is ${size} characters`);
    for (const [name, prop] of Object.entries<any>(schema.properties)) {
      assert.ok(typeof prop.description === 'string' && prop.description.trim().length > 0, `schema property "${name}" needs a non-empty description`);
    }
    assert.equal(schema.properties.action.default, 'status');
    assert.equal(schema.properties.timeout.default, 30);
    assert.equal(schema.properties.max.default, 3000);
    assert.equal(schema.properties.maxWidth.default, 1280);
    assert.equal(schema.properties.offset.default, 0);
    assert.equal(schema.properties.limit.default, 12000);
    assert.match(schema.properties.endpoint.description, /browser\.json/);

    const ctx = { sessionManager: { getSessionId: () => 'drift-browser' } } as any;
    const oldNetwork = await tool.execute('old-net', { action: 'network' } as any, undefined, undefined, ctx);
    const networkMsg = (oldNetwork.content[0] as { text: string }).text;
    assert.match(networkMsg, /network\(urlContains=\.\.\.\)/);
    assert.doesNotMatch(networkMsg, /network\(filter\)/);
  } finally { cleanup(); }
});
