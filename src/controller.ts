import { randomUUID } from 'node:crypto';
import { PreDispatchError } from './bridge-worker.ts';
import { cdpAlive, endpoint, installation, runtime, type Request } from './client.ts';
import { OutOfReach, tunnel } from './tunnel.ts';

export type Viewport = { width: number; height: number; deviceScaleFactor?: number; mobile?: boolean };
export type ColorScheme = 'light' | 'dark' | 'no-preference';
export type Args = { action?: string; endpoint?: string; host?: string; tab?: string; url?: string; viewport?: Viewport; colorScheme?: ColorScheme; isolatedContext?: string;
  code?: string; timeout?: number; max?: number; full?: boolean; maxWidth?: number; receipt?: string; offset?: number; limit?: number };
export type Progress = (text: string) => void;
export type Transport = (request: Request, signal?: AbortSignal, progress?: Progress) => Promise<any>;
export type Probe = (origin: string) => Promise<boolean>;
export type Start = () => Promise<{ endpoint: string }>;
/** Checks that the bridge runtime is ready before launching a browser or dispatching an open. */
export type Preflight = () => void | Promise<void>;
/** The loopback endpoint of the browser on another PC, by ssh name. Throws, with what to do, when there is none. */
export type Link = (host: string) => Promise<string>;
export type Outcome = { value: Record<string, any>; image?: string; mimeType?: string; isError: boolean };

const fields: Record<string, string[]> = {
  status: ['action'], open: ['action', 'endpoint', 'host', 'url', 'viewport', 'colorScheme', 'isolatedContext'], exec: ['action', 'tab', 'code', 'timeout'],
  state: ['action', 'tab', 'max'], screenshot: ['action', 'tab', 'full', 'maxWidth'], close: ['action', 'tab'],
  read: ['action', 'receipt', 'offset', 'limit'],
};

const removed = new Set(['navigate', 'inspect', 'click', 'type', 'evaluate', 'network', 'intercept_start', 'intercept_status', 'intercept_stop']);
const MIGRATION = 'inspect -> state; click/type/evaluate/navigate -> exec with click(id)/type(id,text)/js(expr)/goto(url); '
  + 'network -> exec with network(urlContains=...); intercept_* -> exec with intercept(rules)/intercept_status()/intercept_stop().';
export const OUTPUT_VIEW = 12000;

const PARTIAL_LIMIT = 200_000;
const DEFAULT_TIMEOUT = 30, MAX_TIMEOUT = 300, MAX_CODE = 65536;

function pageUrl(value: unknown): string {
  if (value === 'about:blank') return value;
  if (typeof value !== 'string' || value.length > 8192) throw new Error('Supply an HTTP(S) page URL (or about:blank).');
  const u = new URL(value);
  if (!['https:', 'http:'].includes(u.protocol) || u.username || u.password) throw new Error('Use an HTTP(S) URL without embedded credentials.');
  return value;
}
const integer = (value: unknown, min: number, max: number) => Number.isInteger(value) && (value as number) >= min && (value as number) <= max;
const COLOR_SCHEMES = new Set(['light', 'dark', 'no-preference']);
const VIEWPORT_KEYS = new Set(['width', 'height', 'deviceScaleFactor', 'mobile']);
const ISOLATED_CONTEXT = /^[A-Za-z0-9_-]{1,64}$/;

function validateIsolatedContext(value: unknown): string | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== 'string' || !ISOLATED_CONTEXT.test(value)) {
    throw new Error('isolatedContext must be 1..64 letters, digits, hyphens, or underscores.');
  }
  return value === 'default' ? undefined : value;
}

const contextKey = (origin: string, name: string) => `${origin}\0${name}`;

function validateViewport(value: unknown): Viewport | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('viewport must be an object with width and height.');
  const raw = value as Record<string, unknown>;
  const unknown = Object.keys(raw).find(key => !VIEWPORT_KEYS.has(key));
  if (unknown !== undefined) throw new Error(`Unknown viewport field "${unknown}"; accepts: width, height, deviceScaleFactor, mobile.`);
  if (!integer(raw.width, 1, 16384) || !integer(raw.height, 1, 16384)) throw new Error('viewport.width and viewport.height must be positive integers (1..16384).');
  if (raw.deviceScaleFactor !== undefined && !(typeof raw.deviceScaleFactor === 'number' && Number.isFinite(raw.deviceScaleFactor) && raw.deviceScaleFactor > 0 && raw.deviceScaleFactor <= 10)) {
    throw new Error('viewport.deviceScaleFactor must be a finite number in (0, 10].');
  }
  if (raw.mobile !== undefined && typeof raw.mobile !== 'boolean') throw new Error('viewport.mobile must be true or false.');
  return {
    width: raw.width as number,
    height: raw.height as number,
    ...(raw.deviceScaleFactor !== undefined ? { deviceScaleFactor: raw.deviceScaleFactor as number } : {}),
    ...(raw.mobile !== undefined ? { mobile: raw.mobile as boolean } : {}),
  };
}

function validateColorScheme(value: unknown): ColorScheme | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== 'string' || !COLOR_SCHEMES.has(value)) throw new Error('colorScheme must be "light", "dark", or "no-preference".');
  return value as ColorScheme;
}

function validatePageArgs(action: string, args: Args) {
  if (action === 'exec') {
    if (typeof args.code !== 'string' || !args.code.trim() || args.code.length > MAX_CODE) throw new Error(`Supply code (1..${MAX_CODE} characters) for the cell.`);
    if (args.timeout !== undefined && !(typeof args.timeout === 'number' && args.timeout >= 1 && args.timeout <= MAX_TIMEOUT)) throw new Error(`timeout is seconds, 1..${MAX_TIMEOUT} (default ${DEFAULT_TIMEOUT}).`);
  }
  if (action === 'state' && args.max !== undefined && !integer(args.max, 100, 20000)) throw new Error('max is a character budget, 100..20000 (default 3000).');
  if (action === 'screenshot') {
    if (args.full !== undefined && typeof args.full !== 'boolean') throw new Error('full must be true or false.');
    if (args.maxWidth !== undefined && !integer(args.maxWidth, 100, 4096)) throw new Error('maxWidth is pixels, 100..4096 (default 1280).');
  }
}

/** The text a model reads: a JSON header line, then the cell's own output, then any remaining fields as one JSON line. */
export function render(value: Record<string, any>): string {
  const { status, tab, url, output, preview, ...rest } = value;
  const body = typeof output === 'string' ? output : typeof preview === 'string' ? preview : '';
  const tail = Object.keys(rest).length ? '\n' + JSON.stringify(rest) : '';
  return JSON.stringify({ status, tab, url }) + (body ? '\n' + body.replace(/\n$/, '') : '') + tail;
}

// external: CDP reports a missing target when a tab has already closed.
const TAB_GONE = /No target with given id/i;
const BROWSER_GONE = /Connection refused|WinError 10061/i;
// external: A lost worker destroys its tab cell namespaces.
const WORKER_LOST = /Deadline exceeded|Aborted|worker|Bridge|exited/i;
export class Controller {
  private tabs = new Map<string, { endpoint: string; target: string; session: string; host?: string; browserContextId?: string; opener?: string; url?: string; overrides?: string[] }>();
  private contexts = new Map<string, string>();
  private receipts = new Map<string, string>();
  /** When each running tab last had an action. A resting tab has no entry. */
  private awake = new Map<string, number>();
  private tail: Promise<void> = Promise.resolve();
  /** Owned once: a popup can outlive the tab that opened it. */
  private released = new Set<string>();
  /** Turns held or waited for. */
  private queued = 0;
  /** `start` launches the isolated browser when an `open` without endpoint finds none; without it, that open fails. */
  constructor(private send: Transport, private alive: Probe = cdpAlive, private start?: Start, private link: Link = tunnel, private preflight?: Preflight) {}


  /** The browser context of an isolated tab, for the record that outlives this session. */
  contextOf(tabId: string): string | undefined {
    return this.tabs.get(tabId)?.browserContextId;
  }

  /** Persisted TabRecord metadata for an owned tab, including adopted child tabs. */
  recordOf(tabId: string): { endpoint: string; host?: string; url?: string; context?: string } | undefined {
    const tab = this.tabs.get(tabId);
    if (!tab) return undefined;
    return {
      endpoint: tab.endpoint,
      ...(tab.host ? { host: tab.host } : {}),
      ...(tab.url ? { url: tab.url } : {}),
      ...(tab.browserContextId ? { context: tab.browserContextId } : {}),
    };
  }

  private releaseTab(tabId: string) {
    this.tabs.delete(tabId);
    this.released.add(tabId);
    this.awake.delete(tabId);
  }

  private maxTabsFor(origin: string): number | undefined {
    let other = 0;
    for (const entry of this.tabs.values()) if (entry.endpoint !== origin) other++;
    return other > 0 ? Math.max(0, 16 - other) : undefined;
  }

  /** Applies what each worker saw between replies. */
  private syncChildTabs(...batches: [from: { endpoint: string; host?: string }, result: any][]): Record<string, unknown> {
    const adopted: { tab: string; opener: string; url: string }[] = [];
    const destroyed: string[] = [];
    const warnings: string[] = [];
    const text = (value: unknown) => typeof value === 'string' ? value : '';
    for (const [from, result] of batches) {
      if (Array.isArray(result?.destroyedTabs)) {
        for (const target of result.destroyedTabs) {
          if (typeof target === 'string' && this.tabs.has(target)) {
            this.releaseTab(target);
            destroyed.push(target);
          }
        }
      }
      if (Array.isArray(result?.adoptedTabs)) {
        for (const item of result.adoptedTabs) {
          const target = text(item?.target), session = text(item?.session), opener = text(item?.opener), url = text(item?.url);
          const context = text(item?.browserContextId);
          if (!target || !session || !(this.tabs.has(opener) || this.released.has(opener))) continue;
          const existing = this.tabs.get(target);
          if (existing) {
            existing.session = session;
            if (url) existing.url = url;
            continue;
          }
          if (this.tabs.size >= 16) {
            warnings.push(`Skipped child tab ${target} opened by ${opener}: 16 owned tabs limit reached; close an unneeded owned tab first.`);
            continue;
          }
          this.tabs.set(target, {
            endpoint: from.endpoint,
            target,
            session,
            ...(from.host ? { host: from.host } : {}),
            ...(context ? { browserContextId: context } : {}),
            opener,
            ...(url ? { url } : {}),
          });
          this.awake.set(target, Date.now());
          adopted.push({ tab: target, opener, url });
        }
      }
      if (Array.isArray(result?.warnings)) {
        for (const warning of result.warnings) {
          if (typeof warning === 'string' && warning && !warnings.includes(warning)) warnings.push(warning);
        }
      }
    }
    return {
      ...(adopted.length ? { adoptedTabs: adopted } : {}),
      ...(destroyed.length ? { destroyedTabs: destroyed } : {}),
      ...(warnings.length ? { warnings } : {}),
    };
  }

  /** Popups open and close between calls and only the worker sees it. A running cell reports them in its own reply. */
  private async collectChildTabs(browsers: Record<string, string> | undefined): Promise<Record<string, unknown>> {
    if (this.queued) return {};
    const release = await this.turn();
    try {
      const up = new Map([...this.tabs.values()].filter(tab => browsers?.[tab.endpoint] === 'up').map(tab => [tab.endpoint, tab]));
      const batches = await Promise.all([...up.values()].map(async ({ endpoint, host }) => {
        const from = { endpoint, ...(host ? { host } : {}) };
        // external: A worker that cannot answer keeps its changes for the next action.
        return [from, await this.send({ action: 'sync', ...from }).catch(() => undefined)] as [typeof from, any];
      }));
      return this.syncChildTabs(...batches);
    } finally { release(); }
  }

  private async browsers() {
    const origins = [...new Set([...this.tabs.values()].map(tab => tab.endpoint))];
    if (!origins.length) return undefined;
    const states = await Promise.all(origins.map(async origin => [origin, await this.alive(origin) ? 'up' : 'unreachable'] as const));
    return Object.fromEntries(states);
  }

  private keep(text: string): string {
    const receipt = randomUUID();
    this.receipts.set(receipt, text);
    while (this.receipts.size > 8) this.receipts.delete(this.receipts.keys().next().value!);
    return receipt;
  }

  private view(output: string): Record<string, unknown> {
    if (output.length <= OUTPUT_VIEW) return { output };
    const receipt = this.keep(output), half = OUTPUT_VIEW / 2;
    return { output: `${output.slice(0, half)}\n... ${output.length - OUTPUT_VIEW} characters cut; read receipt ${receipt} for all of it ...\n${output.slice(-half)}`,
      receipt, totalChars: output.length, next: { tool: 'browser_harness', arguments: { action: 'read', receipt } } };
  }
  private read(args: Args) {
    const value = this.receipts.get(args.receipt ?? '');
    if (value === undefined) throw new Error('Receipt unknown/expired. Only the latest 8 results in this session are retained.');
    const offset = args.offset ?? 0, limit = args.limit ?? OUTPUT_VIEW;
    if (!Number.isInteger(offset) || offset < 0 || offset > value.length || !Number.isInteger(limit) || limit < 1 || limit > OUTPUT_VIEW) throw new Error(`Use offset 0..totalChars and limit 1..${OUTPUT_VIEW}.`);
    const nextOffset = offset + limit < value.length ? offset + limit : undefined;
    return { receipt: args.receipt, preview: value.slice(offset, offset + limit), totalChars: value.length, offset,
      next: nextOffset === undefined ? undefined : { tool: 'browser_harness', arguments: { action: 'read', receipt: args.receipt, offset: nextOffset } } };
  }


  /**
   * Stops each tab that had no action for `idleMs`: no frames, timers, media or scripts. The page, its form fields and
   * its login stay as they are, and the next action on the tab wakes it.
   */
  async rest(idleMs: number): Promise<void> {
    const idle = (tab: string) => Date.now() - (this.awake.get(tab) ?? Infinity) >= idleMs;
    for (const tab of [...this.awake.keys()].filter(idle)) {
      const release = await this.turn();
      try {
        if (!idle(tab)) continue;
        this.awake.delete(tab);
        const owned = this.tabs.get(tab);
        if (owned) await this.send({ action: 'rest', ...owned });
      } catch {
        // external: A tab or browser that is already gone has nothing left to stop.
      } finally { release(); }
    }
  }

  private async turn(signal?: AbortSignal): Promise<() => void> {
    const before = this.tail;
    let release!: () => void;
    this.tail = before.then(() => new Promise<void>(resolve => { release = resolve; }));
    this.queued++;
    const done = () => { this.queued--; release(); };
    if (!signal) { await before; return done; }
    let onAbort!: () => void;
    const aborted = new Promise<never>((_, reject) => { onAbort = () => reject(new Error('Aborted before dispatch')); signal.addEventListener('abort', onAbort, { once: true }); });
    try { await Promise.race([before, aborted]); }
    catch (error) { this.queued--; before.then(() => release?.()); throw error; }
    finally { signal.removeEventListener('abort', onAbort); }
    return done;
  }


  /** `progress` receives the whole output a running cell has printed so far; an exec that dies keeps it as its output. */
  async execute(args: Args, signal?: AbortSignal, progress?: Progress): Promise<Outcome> {
    const action = args.action ?? 'status';
    let partial = '';
    let dispatched = false, opening: string | undefined, release: (() => void) | undefined;
    try {
      if (removed.has(action)) throw new Error(`Action "${action}" was removed; ${MIGRATION}`);
      const accepted = fields[action];
      if (!accepted) throw new Error(`Unknown action "${action}"; actions: ${Object.keys(fields).join(', ')}. Start with status; page actions require an owned tab ID.`);
      const stray = Object.keys(args).find(key => !accepted.includes(key));
      if (stray !== undefined) throw new Error(`Unknown field "${stray}" for ${action}; accepts: ${accepted.join(', ')}.`);
      if (action === 'status') {
        const browsers = await this.browsers();
        const deltas = await this.collectChildTabs(browsers);
        const childTabs = [...this.tabs.values()]
          .filter(entry => entry.opener !== undefined)
          .map(entry => ({ tab: entry.target, opener: entry.opener!, url: entry.url ?? '' }));
        return { value: { status: 'ok', ...installation(), tabs: [...this.tabs.keys()], ...(childTabs.length ? { childTabs } : {}), browsers, ...deltas }, isError: false };
      }
      if (action === 'read') return { value: { status: 'ok', ...this.read(args) }, isError: false };
      if (signal?.aborted) throw new Error('Aborted before dispatch');
      release = await this.turn(signal);
      if (signal?.aborted) throw new Error('Aborted before dispatch');
      if (action === 'open') return await this.open(args, signal, origin => { dispatched = true; opening = origin; });
      const tab = this.tabs.get(args.tab ?? '');
      if (!tab) throw new Error('Tab is not owned by this Pi session. Use open, or status for owned IDs. Never adopt personal tabs.');
      validatePageArgs(action, args);
      if (tab.host) await this.link(tab.host);
      const request: Request = { action, ...tab };
      const maxTabs = this.maxTabsFor(tab.endpoint);
      if (maxTabs !== undefined) request.maxTabs = maxTabs;
      if (action === 'exec') Object.assign(request, { code: args.code, timeout: args.timeout ?? DEFAULT_TIMEOUT });
      if (action === 'state') request.max = args.max ?? 3000;
      if (action === 'screenshot') Object.assign(request, { full: args.full ?? false, maxWidth: args.maxWidth ?? 1280 });
      if (action !== 'close' && !this.awake.has(args.tab!)) request.wake = true;
      dispatched = true;
      const onOutput = action === 'exec' ? (text: string) => {
        if (!text || partial.length >= PARTIAL_LIMIT) return;
        partial += text;
        progress?.(partial);
      } : undefined;
      const result = await this.send(request, signal, onOutput);
      if (action === 'close') {
        if (result?.success !== true) throw new Error('Browser did not confirm tab closure. Inspect before retry.');
        this.releaseTab(args.tab!);
        const deltas = this.syncChildTabs([tab, result]);
        return { value: { status: 'ok', tab: args.tab, ...deltas }, isError: false };
      }
      if (typeof result?.url === 'string' && result.url) tab.url = result.url;
      const deltas = this.syncChildTabs([tab, result]);
      if (action === 'screenshot') {
        if (typeof result?.data !== 'string' || result.data.length > 6 * 1024 * 1024) throw new Error('Screenshot missing or exceeds 6 MiB.');
        const note = this.rejoined(args.tab!, result);
        return { value: { status: 'ok', tab: args.tab, ...(result.url ? { url: result.url } : {}), format: 'jpeg', width: result.width, height: result.height,
          ...(note ? { note } : {}), ...deltas },
          image: result.data, mimeType: 'image/jpeg', isError: false };
      }
      const outcome = this.cell(args.tab!, result);
      const note = this.rejoined(args.tab!, result);
      if (note) outcome.value.note = note;
      Object.assign(outcome.value, deltas);
      return outcome;
    } catch (error) {
      // external: A tab already closed in Chromium must be released locally to avoid a stale ownership slot.

      const refused = error instanceof Error && BROWSER_GONE.test(error.message);
      if (action === 'close' && dispatched && error instanceof Error && (refused || TAB_GONE.test(error.message))) {
        this.releaseTab(args.tab!);
        return { value: { status: 'ok', tab: args.tab, note: refused ? 'Nothing answers at the endpoint; ownership released. Behind a dropped tunnel the tab may still be open.'
          : 'The browser no longer had this tab; ownership released.' }, isError: false };
      }
      // external: An unreachable browser invalidates its tabs.
      const owned = this.tabs.get(args.tab ?? ''), host = owned?.host ?? args.host;
      if (error instanceof OutOfReach) {
        return { value: { status: 'error', ...(args.tab ? { tab: args.tab } : {}), message: error.message,
          ...(owned ? { recovery: 'Nothing was sent. The tab may still be open there: use the same tab when the PC answers again.' } : {}) }, isError: true };
      }
      if (error instanceof PreDispatchError) {
        return { value: { status: 'error', ...(args.tab ? { tab: args.tab } : {}), message: error.message.slice(0, 500),
          tabs: [...this.tabs.keys()], next: { tool: 'browser_harness', arguments: { action: 'status' } },
          recovery: owned
            ? 'Nothing reached the page; the bridge worker failed before dispatch. Fix the cause above and retry, or check status.'
            : 'Nothing reached a page; no tab was opened. Fix the cause above and retry.' }, isError: true };
      }
      const origin = dispatched ? owned?.endpoint ?? opening : undefined;
      const dead = origin !== undefined && !await this.alive(origin);
      const text = error instanceof Error ? error.message.slice(0, 500) : 'Browser request failed.';
      if (dispatched && owned && TAB_GONE.test(text)) {
        this.releaseTab(args.tab!);
        return { value: { status: 'error', tab: args.tab, message: 'This tab is closed: by a person, by its page, or by this tool after a day without use. Open a new one.' }, isError: true };
      }
      const lost = dispatched && action === 'exec' && WORKER_LOST.test(text) ? ' REPL restarted, variables lost.' : '';
      return { value: { status: dispatched ? 'outcome_uncertain' : 'invalid_input', ...(args.tab ? { tab: args.tab } : {}),
        message: text + lost,
        ...(partial ? this.view(partial) : {}),
        ...(dead ? { browser: 'unreachable' } : {}),
        tabs: [...this.tabs.keys()], next: { tool: 'browser_harness', arguments: { action: 'status' } },
        recovery: dead && host ? `The connection to ${host} ended during this step, and its tabs may still be open. Read the state of the same tab: that connects again. Do not replay effects.`
          : dead ? `The browser at ${origin} does not answer: it closed or crashed, and its tabs went with it. ${this.start ? 'Open a new tab without endpoint: that starts the isolated browser again' : `Start the isolated browser again (${installation().start}), open a new tab on the endpoint it prints`}, and read the page state there; do not replay effects.`
          : dispatched ? 'Do not replay an effect. Read the owned tab state first.' : 'Nothing reached a page. Correct the input, or the cause the message names, before executing.' }, isError: true };
    } finally {
      if (dispatched && this.tabs.has(args.tab ?? '')) this.awake.set(args.tab!, Date.now());
      release?.();
    }
  }


  /** The note for a tab the bridge had to attach to again, because its connection to the browser had ended. */
  private rejoined(tab: string, result: any): string | undefined {
    const owned = this.tabs.get(tab);
    if (!owned) return undefined;
    const names = (list: unknown) => Array.isArray(list) ? list.filter((item): item is string => typeof item === 'string' && item.length > 0) : [];
    const before = owned.overrides ?? [];
    if (Array.isArray(result?.overrides)) owned.overrides = names(result.overrides);
    if (typeof result?.session !== 'string' || result.session === owned.session) return undefined;
    owned.session = result.session;
    const reported = names(result.cleared);
    const cleared = reported.length || result.kept ? reported : before;
    const base = `The connection to this tab had ended and was made again: same tab and page, variables ${result?.kept ? 'kept' : 'lost'}`;
    if (cleared.length) return `${base}; cleared overrides: ${cleared.join(', ')}.`;
    if (!result?.kept) return `${base}; prior overrides were lost.`;
    return `${base}.`;
  }

  private cell(tab: string, result: any): Outcome {
    if (typeof result?.status !== 'string' || typeof result?.output !== 'string') throw new Error('Bridge returned a malformed cell result; outcome uncertain.');
    const status = result.status;
    const value = { status, tab, ...(typeof result.url === 'string' && result.url ? { url: result.url } : {}), ...this.view(result.output),
      ...(typeof result.error === 'string' && result.error ? { message: result.error.slice(0, 1500) } : {}),
      ...(status === 'outcome_uncertain' ? { recovery: 'An effect was dispatched before the cell failed. Do not replay it: read state first.' } : {}) };
    return { value, isError: status !== 'ok' };
  }

  private async open(args: Args, signal: AbortSignal | undefined, dispatch: (origin: string) => void): Promise<Outcome> {
    if (this.tabs.size >= 16) throw new Error('16 owned tabs already open; close an unneeded owned tab first.');
    const { host } = args, url = pageUrl(args.url ?? 'about:blank');
    const viewport = validateViewport(args.viewport);
    const colorScheme = validateColorScheme(args.colorScheme);
    const isolatedContext = validateIsolatedContext(args.isolatedContext);
    if (host !== undefined && args.endpoint !== undefined) throw new Error('Use host (another PC) or endpoint (this machine), not both.');
    let origin = host === undefined ? endpoint(args.endpoint) : undefined;
    await this.preflight?.();
    if (origin === undefined) origin = await this.link(host!);
    if (this.start && host === undefined && args.endpoint === undefined && !await this.alive(origin)) {
      const started = await this.start().catch(error => { throw new Error(`The isolated browser did not start or answer: ${error.message}`, { cause: error }); });
      origin = endpoint(started.endpoint);
    }
    if (signal?.aborted) throw new Error('Aborted before dispatch');
    dispatch(origin);
    const away = host !== undefined ? { host } : {};
    const existingContextId = isolatedContext ? this.contexts.get(contextKey(origin, isolatedContext)) : undefined;
    const { outdated } = runtime();
    const maxTabs = this.maxTabsFor(origin);
    const limit = maxTabs !== undefined ? { maxTabs } : {};
    const result = await this.send({
      action: 'open',
      endpoint: origin,
      ...limit,
      ...away,
      ...(viewport ? { viewport } : {}),
      ...(colorScheme ? { colorScheme } : {}),
      ...(isolatedContext ? { isolatedContext } : {}),
      ...(existingContextId ? { browserContextId: existingContextId } : {}),
    }, signal);
    if (typeof result?.target !== 'string' || typeof result?.session !== 'string') throw new Error('Bridge did not return tab identity; outcome uncertain.');
    const browserContextId = isolatedContext ? (typeof result.browserContextId === 'string' ? result.browserContextId : existingContextId) : undefined;
    if (isolatedContext && browserContextId) this.contexts.set(contextKey(origin, isolatedContext), browserContextId);
    this.tabs.set(result.target, {
      endpoint: origin,
      target: result.target,
      session: result.session,
      ...away,
      ...(browserContextId ? { browserContextId } : {}),
      overrides: [...(result.viewport ? ['viewport'] : []), ...(result.colorScheme ? ['emulation'] : [])],
    });
    const tab = result.target;
    this.awake.set(tab, Date.now());
    const hostNote = host === undefined
      ? ''
      : isolatedContext
        ? ` It runs in isolated context "${isolatedContext}" on ${host}, separate from the everyday profile's cookies and storage.`
        : ` It is the everyday browser of ${host}, with the logins of that profile: check the account before acting.`;
    const appliedViewport = result.viewport ?? viewport;
    const appliedColorScheme = result.colorScheme ?? colorScheme;
    const opened = {
      endpoint: origin,
      ...away,
      ...(host !== undefined ? { profile: isolatedContext ? 'isolated' : (result.profile ?? 'unknown') } : {}),
      ...(isolatedContext ? { isolatedContext } : {}),
      ...(appliedViewport !== undefined ? { viewport: appliedViewport } : {}),
      ...(appliedColorScheme !== undefined ? { colorScheme: appliedColorScheme } : {}),
      exec: 'allowed',
      ...(outdated ? { outdated } : {}),
      note: 'exec runs Python cells on this owned tab only (goto, state, click, type, js, network, ...); it never reaches other tabs.' + hostNote,
      next: { tool: 'browser_harness', arguments: { action: 'state', tab } },
    };
    const from = { endpoint: origin, ...away };
    if (url === 'about:blank') return { value: { status: 'ok', tab, ...opened, ...this.syncChildTabs([from, result]) }, isError: false };
    let reply: any;
    const loaded = await this.send({ action: 'exec', ...this.tabs.get(tab)!, ...limit, code: `goto(${JSON.stringify(url)})`, timeout: DEFAULT_TIMEOUT }, signal)
      .then(answer => {
        reply = answer;
        const current = this.tabs.get(tab);
        if (current && typeof reply?.url === 'string' && reply.url) current.url = reply.url;
        return this.cell(tab, reply);
      }, (error: Error): Outcome => ({ value: { status: error instanceof PreDispatchError ? 'error' : 'outcome_uncertain', tab, message: `The tab is open, its page did not load: ${error.message.slice(0, 500)}` }, isError: true }));
    return { value: { ...this.syncChildTabs([from, result], [from, reply]), ...loaded.value, ...opened, status: loaded.value.status }, isError: loaded.isError };
  }
}
