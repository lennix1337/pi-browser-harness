import { execFileSync } from 'node:child_process';
import { existsSync, readdirSync, readFileSync, realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = fileURLToPath(new URL('../', import.meta.url));
export const python = join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const runtimeHome = () => process.env.PI_BROWSER_HARNESS_HOME ?? join(homedir(), '.cache', 'pi-browser-harness');
/** The CDP origin of the isolated browser `npm run browser -- start` recorded; its port changes on every start. */
export function recordedEndpoint(home = runtimeHome()): string | undefined {
  try {
    const { endpoint } = JSON.parse(readFileSync(join(home, 'browser.json'), 'utf8'));
    return typeof endpoint === 'string' ? endpoint : undefined;
  } catch { return undefined; }
}
export function endpoint(value = process.env.PI_BROWSER_HARNESS_CDP_URL ?? recordedEndpoint() ?? 'http://127.0.0.1:9333') {
  const u = new URL(value);
  if (u.protocol !== 'http:' || !['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname)
    || u.username || u.password || u.pathname !== '/' || u.search || u.hash) {
    throw new Error('Use a loopback HTTP CDP origin, e.g. http://127.0.0.1:9333. Remote/cloud endpoints require a separate explicit integration.');
  }
  return u.origin;
}
export type Request = Record<string, unknown> & { action: string; endpoint: string };
/**
 * Host-side deadline of one request. A cell gets its own timeout plus a margin for the reply; a screenshot gets the
 * first capture wait (4 s) plus the retry after bringing the tab forward (upstream IPC bound, 60 s) plus margin. The worker
 * is killed when it passes.
 */
export const bridgeDeadline = (request: { action: string; timeout?: unknown }) =>
  request.action === 'exec' ? (typeof request.timeout === 'number' ? request.timeout : 30) * 1000 + 5000
    : request.action === 'screenshot' ? 90000 : 45000;

/** Whether a CDP origin still answers: one GET of /json/version, never a page attach. */
export async function cdpAlive(origin: string, timeoutMs = 2000): Promise<boolean> {
  try { return (await fetch(`${origin}/json/version`, { signal: AbortSignal.timeout(timeoutMs), redirect: 'error' })).ok; }
  catch { return false; }
}


function head(): string | undefined {
  if (!existsSync(join(root, '.git'))) return undefined;
  try { return execFileSync('git', ['-C', root, 'rev-parse', '--short', 'HEAD'], { encoding: 'utf8', timeout: 2000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] }).trim() || undefined; }
  catch { return undefined; }
}

/** Quotes a filesystem path for copy-pasted shell commands on POSIX shells and Windows. */
export function quotePath(value: string, platform: NodeJS.Platform = process.platform): string {
  if (platform === 'win32') return `"${value.replace(/"/g, '""')}"`;
  return `"${value.replace(/(["\\$`])/g, '\\$1')}"`;
}

/** The browser-harness in .venv. A pull moves the pin in pyproject.toml, never what is installed: `outdated` says so until the setup runs. */
export function runtime(home = root): { version?: string; outdated?: string } {
  const pyproject = join(home, 'pyproject.toml');
  const pin = existsSync(pyproject) ? readFileSync(pyproject, 'utf8').match(/"browser-harness==([^"]+)"/)?.[1] : undefined;
  const packages = join(home, '.venv', process.platform === 'win32' ? 'Lib' : 'lib/python3.12', 'site-packages');
  const found = existsSync(packages) ? readdirSync(packages).map(name => name.match(/^browser_harness-(.+)\.dist-info$/)?.[1]).find(Boolean) : undefined;
  return { ...(found ? { version: `browser-harness ${found}` } : {}),
    ...(found && found !== pin ? { outdated: `browser-harness ${pin} is pinned but ${found} is installed: run cd ${quotePath(home)} && npm run setup` } : {}) };
}

export function installation(home = root) {
  const sha = home === root ? head() : undefined;
  const target = existsSync(home) ? realpathSync.native(home) : home;
  const py = join(home, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
  return { root: target, ...(sha ? { head: sha } : {}), installed: existsSync(py), ...runtime(home),
    defaultEndpoint: endpoint(), runtimeHome: runtimeHome(),
    setup: `cd ${quotePath(home)} && npm run setup`, start: `cd ${quotePath(home)} && npm run browser -- start`,
    scope: 'Owned tabs only; status never attaches or launches (it only asks each owned tab\'s browser /json/version). Local CDP. No cloud, telemetry or recordings.' };
}
