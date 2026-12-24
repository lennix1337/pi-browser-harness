import { mkdirSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { endpoint } from './client.ts';
import { tunnel } from './tunnel.ts';

/** A tab without an action for this long is closed, whatever became of the session that opened it. */
export const CLOSE_AFTER_MS = 24 * 60 * 60_000;

const ID = /^[0-9A-F]{32}$/;
type Entry = { endpoint: string; host?: string; url?: string };

/** One file per open tab in `dir`, its mtime the last action: the only tabs this tool may close without being asked. */
export class TabRecord {
  constructor(private dir: string, private link: typeof tunnel = tunnel, private request: typeof fetch = fetch) {}

  private file(tab: string) { return join(this.dir, `${tab}.json`); }
  private entry(tab: string) { return JSON.parse(readFileSync(this.file(tab), 'utf8')) as Entry; }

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

  closed(tab: string) { rmSync(this.file(tab), { force: true }); }

  /** Closes the tabs nobody used for a day. One that has to stay is looked at again a day later. */
  async closeUnused(now = Date.now()): Promise<string[]> {
    let names: string[];
    try { names = readdirSync(this.dir); } catch { return []; }
    const done: string[] = [];
    for (const tab of names.map(name => name.replace(/\.json$/, '')).filter(name => ID.test(name))) {
      try {
        if (now - statSync(this.file(tab)).mtimeMs < CLOSE_AFTER_MS) continue;
        if (await this.close(tab, this.entry(tab)).catch(() => false)) { this.closed(tab); done.push(tab); }
        else utimesSync(this.file(tab), now / 1000, now / 1000);
      } catch {
        // external: Another session closed this tab at the same moment.
      }
    }
    return done;
  }

  /** Whether the tab is gone now. It stays while its browser is out of reach, and on another PC once a person took it elsewhere. */
  private async close(tab: string, { host, url = 'about:blank', ...local }: Entry): Promise<boolean> {
    const origin = host ? await this.link(host) : endpoint(local.endpoint);
    const ask = (path: string) => this.request(origin + path, { signal: AbortSignal.timeout(5000), redirect: 'error' });
    try {
      if (host) {
        const pages = await (await ask('/json/list')).json() as { id: string; url: string }[];
        if (pages.some(page => page.id === tab && page.url !== url)) return false;
      }
      const reply = await ask(`/json/close/${tab}`);
      return reply.ok || reply.status === 404;
    } catch (error) {
      // external: Nothing listens where this browser was, so its tabs ended with it.
      return !host && (error as { cause?: { code?: string } }).cause?.code === 'ECONNREFUSED';
    }
  }
}
