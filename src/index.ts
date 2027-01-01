import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { Type } from 'typebox';
import { Controller, render, type ColorScheme, type Viewport } from './controller.ts';
import { BridgeSession, type Options as BridgeOptions } from './bridge-worker.ts';
import { realpathSync } from 'node:fs';
import { resolve } from 'node:path';
import { root } from './client.ts';
import { activity, closeIdle, record, startShared, tabs, touch } from '../scripts/browser.mjs';
import { TabRecord } from './tabs.ts';

/** The isolated browser closes after this long without a page action; 0 keeps it open. */
export interface IdleOptions { minutes?: number; everyMs?: number; record?: string; activity?: string; tabs?: string }
export interface ExtensionOptions { bridge?: BridgeOptions; idle?: IdleOptions }

/** A tab without an action for this long rests: only then, so an upload or a page that is still working is not cut. */
export const REST_AFTER_MS = 10 * 60_000;

// external: Windows paths are case-insensitive and can refer to the same directory through links.
function canonical(path: string): string {
  let real: string;
  try { real = realpathSync.native(path); } catch { real = resolve(path); }
  return process.platform === 'win32' ? real.toLowerCase() : real;
}


function selected(only = process.env.PI_BROWSER_HARNESS_ONLY_ROOT): boolean {
  return only === undefined || only === '' || canonical(only) === canonical(root);
}

function idleMinutes(value = process.env.PI_BROWSER_HARNESS_IDLE_MINUTES) {
  const minutes = value === undefined || value === '' ? 30 : Number(value);
  return Number.isFinite(minutes) && minutes >= 0 ? minutes : 30;
}


// external: Only a Linux host is a server; on Windows and macOS a browser that opens by itself is a window on someone's screen.
const start = process.platform === 'linux' && !process.env.PI_BROWSER_HARNESS_CDP_URL ? startShared : undefined;

export function browserHarnessExtension(options: ExtensionOptions = {}) {
  return (pi: ExtensionAPI) => extension(pi, options);
}

function extension(pi: ExtensionAPI, options: ExtensionOptions) {
  if (!selected()) return;
  const sessions = new Map<string, Controller>();

  const bridges = new Map<string, BridgeSession>();
  const idle = { minutes: options.idle?.minutes ?? idleMinutes(), file: options.idle?.record ?? record, used: options.idle?.activity ?? activity };
  const opened = new TabRecord(options.idle?.tabs ?? tabs);
  let cleaningTabs = false;
  const checkTabs = async () => {
    if (cleaningTabs) return;
    cleaningTabs = true;
    try { await opened.closeUnused(); }
    catch {
      // external: An unclassified probe failure must not stop future tab sweeps.
    }
    finally { cleaningTabs = false; }
  };
  // external: An idle browser retains multiple processes until it is closed.
  let checkingIdle = false;
  const checkIdle = async () => {
    if (checkingIdle || idle.minutes <= 0) return;
    checkingIdle = true;
    try { await closeIdle(idle.file, idle.used, idle.minutes * 60_000); }
    catch {
      // external: An unclassified probe failure does not prove that the browser is idle.
    }
    finally { checkingIdle = false; }
  };
  const timer = setInterval(() => {
    void checkTabs();
    void checkIdle();
    for (const controller of sessions.values()) void controller.rest(REST_AFTER_MS);
  }, options.idle?.everyMs ?? 60_000);
  timer.unref();
  const used = () => { try { touch(idle.used); } catch {  } };
  pi.on('session_shutdown', async () => {
    clearInterval(timer);
    await Promise.all([...bridges.values()].map(bridge => bridge.close()));
  });
  pi.registerTool({
    name: 'browser_harness', label: 'Browser Harness',
    description: 'Exec: goto() back() forward() reload() state() find() click() type() press() scroll() upload() downloads() wait_for_download() js() webmcp_tools() webmcp_call(name, args) visible() wait_for() wait_for_network_idle() wait_for_response() wait_for_request() network(**criteria) network_detail() network_body() websockets() websocket_frames() sse_events() intercept() intercept_status() intercept_stop() trace_start() trace_stop() trace_status() heap_snapshot() memory_metrics() cookies() cookie_set() cookie_delete() cookie_clear() local_storage() local_storage_set() local_storage_delete() local_storage_clear() session_storage() session_storage_set() session_storage_delete() session_storage_clear() storage_state_save() storage_state_load() grant_permissions() clear_permissions() dialog() resize() emulate() screenshot() pdf() cdp().',
    parameters: Type.Object({
      action: Type.Optional(Type.Unsafe<string>({ type: 'string', enum: ['status', 'open', 'exec', 'state', 'screenshot', 'close', 'read'], default: 'status', description: 'op' })),
      endpoint: Type.Optional(Type.String({ description: 'browser.json' })),
      host: Type.Optional(Type.String({ description: 'ssh' })),
      tab: Type.Optional(Type.String({ description: 'tab ID' })),
      url: Type.Optional(Type.String({ description: 'URL' })),
      viewport: Type.Optional(Type.Unsafe<Viewport>({ type: 'object', description: '{width,height,mobile?}' })),
      colorScheme: Type.Optional(Type.Unsafe<ColorScheme>({ type: 'string', enum: ['light', 'dark', 'no-preference'], description: 'color' })),
      isolatedContext: Type.Optional(Type.String({ description: 'ctx' })),
      code: Type.Optional(Type.String({ description: 'Python' })),
      timeout: Type.Optional(Type.Number({ default: 30, description: 'exec: s' })),
      max: Type.Optional(Type.Integer({ default: 3000, description: 'chars' })),
      full: Type.Optional(Type.Boolean({ description: 'full' })),
      maxWidth: Type.Optional(Type.Integer({ default: 1280, description: 'px' })),
      receipt: Type.Optional(Type.String({ description: 'read: id' })),
      offset: Type.Optional(Type.Integer({ default: 0, description: 'read: off' })),
      limit: Type.Optional(Type.Integer({ default: 12000, description: 'read: max' })),
    }, { additionalProperties: false }),
    async execute(_id, params, signal, update, ctx) {
      const session = ctx.sessionManager.getSessionId();
      let controller = sessions.get(session);
      if (!controller) {
        if (sessions.size >= 32) throw new Error('32 browser session controllers retained; reload only after finishing/recording existing browser work.');
        const bridge = new BridgeSession(options.bridge);
        bridges.set(session, bridge);
        sessions.set(session, controller = new Controller((request, signal, progress) => bridge.send(request, signal, progress), undefined, start, undefined, () => bridge.preflight()));
      }
      const busy = params.action !== undefined && !['status', 'read'].includes(params.action);
      if (busy) used();
      const result = await controller.execute(params, signal, text => update?.({ content: [{ type: 'text', text: text.length > 1500 ? `...${text.slice(-1500)}` : text }], details: { status: 'running' } }));
      if (busy) used();
      const { tab, endpoint, host, url } = result.value;
      if (params.action === 'open' && tab) opened.opened(tab, { endpoint, host, url, context: controller.contextOf(tab) });
      else if (params.action === 'close' && !result.isError) opened.closed(params.tab!);
      else if (busy && params.tab) {
        if (controller.recordOf(params.tab)) opened.used(params.tab, url);
        else opened.closed(params.tab);
      }
      if (Array.isArray(result.value.adoptedTabs)) {
        for (const child of result.value.adoptedTabs) {
          const info = typeof child?.tab === 'string' ? controller.recordOf(child.tab) : undefined;
          if (info) opened.opened(child.tab, info);
        }
      }
      if (Array.isArray(result.value.destroyedTabs)) {
        for (const gone of result.value.destroyedTabs) {
          if (typeof gone === 'string') opened.closed(gone);
        }
      }
      const content: ({ type: 'text'; text: string } | { type: 'image'; mimeType: string; data: string })[] = [{ type: 'text', text: render(result.value) }];
      if (result.image) content.push({ type: 'image', mimeType: result.mimeType ?? 'image/jpeg', data: result.image });
      return { content, details: result.value, isError: result.isError };
    },
  });
}

export default browserHarnessExtension();
