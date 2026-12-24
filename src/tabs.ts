import { mkdirSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { endpoint } from './client.ts';
import { tunnel } from './tunnel.ts';

/** A tab without an action for this long is closed, whatever became of the session that opened it. */
export const CLOSE_AFTER_MS = 24 * 60 * 60_000;

const ID = /^[0-9A-F]{32}$/;
type Entry = { endpoint: string; host?: string };

/** One file per open tab in `dir`, its mtime the last action: the only tabs this tool may close without being asked. */
export class TabRecord {
  constructor(private dir: string, private link: typeof tunnel = tunnel, private request: typeof fetch = fetch) {}

  private file(tab: string) { return join(this.dir, `${tab}.json`); }

  opened(tab: string, entry: Entry) {
    if (!ID.test(tab)) return;
    mkdirSync(this.dir, { recursive: true });
    writeFileSync(this.file(tab), JSON.stringify(entry));
  }

  used(tab: string, at = Date.now()) {
    try { utimesSync(this.file(tab), at / 1000, at / 1000); }
    catch {
      // external: A tab closed by another session has no file any more.
    }
  }

  closed(tab: string) { rmSync(this.file(tab), { force: true }); }

  /** Closes the tabs nobody used for a day. One whose browser is out of reach is tried again a day later. */
  async closeUnused(now = Date.now()): Promise<string[]> {
    let names: string[];
    try { names = readdirSync(this.dir); } catch { return []; }
    const done: string[] = [];
    for (const tab of names.map(name => name.replace(/\.json$/, '')).filter(name => ID.test(name))) {
      try {
        if (now - statSync(this.file(tab)).mtimeMs < CLOSE_AFTER_MS) continue;
        const entry = JSON.parse(readFileSync(this.file(tab), 'utf8')) as Entry;
        const gone = await this.close(tab, entry);
        if (gone) { this.closed(tab); done.push(tab); } else this.used(tab, now);
      } catch { this.used(tab, now); }
    }
    return done;
  }

  private async close(tab: string, entry: Entry): Promise<boolean> {
    const origin = entry.host ? await this.link(entry.host) : endpoint(entry.endpoint);
    try {
      const reply = await this.request(`${origin}/json/close/${tab}`, { signal: AbortSignal.timeout(5000), redirect: 'error' });
      return reply.ok || reply.status === 404;
    } catch (error) {
      // external: Nothing listens where this browser was, so its tabs ended with it.
      return ((error as { cause?: { code?: string } }).cause?.code) === 'ECONNREFUSED';
    }
  }
}
