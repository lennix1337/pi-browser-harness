import { mkdirSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { endpoint } from './client.ts';
import { tunnel } from './tunnel.ts';

/** A tab without an action for this long is closed, whatever became of the session that opened it. */
export const CLOSE_AFTER_MS = 24 * 60 * 60_000;

const ID = /^[0-9A-F]{32}$/;
const CLOSE_CONCURRENCY = 5;
type Entry = { endpoint: string; host?: string; url?: string; context?: string };

async function runBounded<T>(items: T[], limit: number, work: (item: T) => Promise<void>) {
  let next = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) await work(items[next++]!);
  });
  await Promise.all(workers);
}

function isRefused(error: unknown): boolean {
  return (error as { cause?: { code?: string } })?.cause?.code === 'ECONNREFUSED';
}

/** One file per open tab in `dir`, its mtime the last action: the only tabs this tool may close without being asked. */
export class TabRecord {
  constructor(private dir: string, private link: typeof tunnel = tunnel, private request: typeof fetch = fetch) {}

  private file(tab: string) { return join(this.dir, `${tab}.json`); }
  private entry(tab: string) { return JSON.parse(readFileSync(this.file(tab), 'utf8')) as Entry; }

  private defer(tab: string, now: number) {
    try { utimesSync(this.file(tab), now / 1000, now / 1000); }
    catch {
      // external: Another session closed this tab at the same moment.
    }
  }

  private ask(origin: string, path: string) {
    return this.request(origin + path, { signal: AbortSignal.timeout(5000), redirect: 'error' });
  }

  /** The bridge's check when it closes a tab: an isolated context the browser shows no other page in is disposed. */
  private async dispose(origin: string, closed: string[], contexts: Map<string, string>, now: number) {
    const kept = closed.filter(tab => contexts.has(tab));
    if (!kept.length) return;
    try {
      const { webSocketDebuggerUrl } = await (await this.ask(origin, '/json/version')).json() as { webSocketDebuggerUrl: string };
      const socket = new WebSocket(webSocketDebuggerUrl);
      let id = 0;
      const next = (type: 'open' | 'message') => new Promise<any>((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('timeout')), 5000);
        socket.addEventListener(type, event => { clearTimeout(timer); resolve(event); }, { once: true });
        socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('socket')); }, { once: true });
      });
      const call = async (method: string, params = {}) => {
        const reply = next('message');
        socket.send(JSON.stringify({ id: ++id, method, params }));
        const { result, error } = JSON.parse((await reply).data);
        if (error) throw new Error(error.message);
        return result;
      };
      try {
        await next('open');
        const { targetInfos } = await call('Target.getTargets') as { targetInfos: { type: string; targetId: string; browserContextId?: string }[] };
        const left = new Set(((await call('Target.getBrowserContexts')) as { browserContextIds: string[] }).browserContextIds);
        for (const tab of kept) {
          const browserContextId = contexts.get(tab)!;
          const used = targetInfos.some(info => info.type === 'page' && info.browserContextId === browserContextId && !closed.includes(info.targetId));
          if (used) { this.defer(tab, now); continue; }
          if (left.delete(browserContextId)) await call('Target.disposeBrowserContext', { browserContextId });
          this.forget(tab);
        }
      } finally { socket.close(); }
    } catch (error) {
      for (const tab of kept) if (isRefused(error)) this.forget(tab); else this.defer(tab, now);
    }
  }

  opened(tab: string, entry: Entry) {
    if (!ID.test(tab)) return;
    mkdirSync(this.dir, { recursive: true });
    writeFileSync(this.file(tab), JSON.stringify(entry));
  }

  used(tab: string, url?: string) {
    try { writeFileSync(this.file(tab), JSON.stringify({ ...this.entry(tab), ...(url ? { url } : {}) })); }
    catch {
      // external: A tab closed by another session has no file any more.
    }
  }

  private forget(tab: string) { rmSync(this.file(tab), { force: true }); }

  /** A record with a context stays until the daily cleanup confirms that the context is gone. */
  closed(tab: string) {
    try { if (this.entry(tab).context) return; }
    catch {
      // external: No readable record, so no context to remember.
    }
    this.forget(tab);
  }

  /** Closes the tabs nobody used for a day. One that has to stay is looked at again a day later. */
  async closeUnused(now = Date.now()): Promise<string[]> {
    let names: string[];
    try { names = readdirSync(this.dir); } catch { return []; }
    const remote = new Map<string, { tab: string; url: string }[]>();
    const local = new Map<string, string[]>();
    const contexts = new Map<string, string>();
    for (const tab of names.map(name => name.replace(/\.json$/, '')).filter(name => ID.test(name))) {
      try {
        if (now - statSync(this.file(tab)).mtimeMs < CLOSE_AFTER_MS) continue;
        const entry = this.entry(tab);
        if (entry.context) contexts.set(tab, entry.context);
        if (entry.host) {
          const group = remote.get(entry.host) ?? [];
          group.push({ tab, url: entry.url ?? 'about:blank' });
          remote.set(entry.host, group);
        } else {
          let origin: string;
          try { origin = endpoint(entry.endpoint); }
          catch { this.defer(tab, now); continue; }
          const group = local.get(origin) ?? [];
          group.push(tab);
          local.set(origin, group);
        }
      } catch {
        // external: Another session closed this tab at the same moment.
      }
    }

    const done: string[] = [];

    for (const [host, items] of remote) {
      let origin: string;
      try { origin = await this.link(host); }
      catch {
        for (const item of items) this.defer(item.tab, now);
        continue;
      }
      let urls: Map<string, string>;
      try {
        const reply = await this.ask(origin, '/json/list');
        if (!reply.ok) throw new Error(`/json/list failed with status ${reply.status}`);
        const pages = await reply.json() as { id: string; url: string }[];
        if (!Array.isArray(pages)) throw new Error('/json/list returned non-array payload');
        urls = new Map(pages.map(page => [page.id, page.url]));
      } catch {
        for (const item of items) this.defer(item.tab, now);
        continue;
      }
      const toClose: string[] = [];
      for (const item of items) {
        if (urls.has(item.tab) && urls.get(item.tab) !== item.url) this.defer(item.tab, now);
        else toClose.push(item.tab);
      }
      await runBounded(toClose, CLOSE_CONCURRENCY, async tab => {
        const closed = await this.ask(origin, `/json/close/${tab}`)
          .then(reply => reply.ok || reply.status === 404)
          .catch(() => false);
        if (closed) { this.closed(tab); done.push(tab); }
        else this.defer(tab, now);
      });
      await this.dispose(origin, toClose.filter(tab => done.includes(tab)), contexts, now);
    }

    for (const [origin, tabs] of local) {
      let gone = false;
      await runBounded(tabs, CLOSE_CONCURRENCY, async tab => {
        if (gone) { this.closed(tab); done.push(tab); return; }
        try {
          const reply = await this.ask(origin, `/json/close/${tab}`);
          if (reply.ok || reply.status === 404) { this.closed(tab); done.push(tab); }
          else this.defer(tab, now);
        } catch (error) {
          // external: Nothing listens where this browser was, so its tabs ended with it.
          if (gone || isRefused(error)) { gone = true; this.closed(tab); done.push(tab); }
          else this.defer(tab, now);
        }
      });
      await this.dispose(origin, tabs.filter(tab => done.includes(tab)), contexts, now);
    }

    return done;
  }
}
