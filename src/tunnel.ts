import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { connect } from 'node:net';
import { cdpAlive } from './client.ts';

const BROWSER_PORT = 9222;

/** Same host, same local port, in every session: a tunnel one of them opened serves all. The range is below the ports systems hand out. */
export const tunnelPort = (host: string) => 20000 + createHash('sha256').update(host).digest().readUInt32BE() % 10000;

const listening = (port: number) => new Promise<boolean>(resolve => {
  const socket = connect(port, '127.0.0.1', () => { socket.destroy(); resolve(true); });
  socket.once('error', () => resolve(false));
});

function ssh(args: string[]): Promise<{ code: number | null; stderr: string }> {
  return new Promise((resolve, reject) => {
    const child = spawn('ssh', args, { stdio: ['ignore', 'ignore', 'pipe'], windowsHide: true });
    let stderr = '';
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.once('error', reject);
    // external: ssh -f exits once the tunnel is up and leaves a copy of itself holding stderr, so then the pipe never closes.
    child.once('exit', code => { if (code === 0) { child.stderr.destroy(); resolve({ code, stderr }); } });
    child.once('close', code => resolve({ code, stderr }));
  });
}

/** Another PC, or the browser on it, does not answer. Nothing was sent to a page; the message says what to do. */
export class OutOfReach extends Error {}

export type TunnelIo = { alive?: typeof cdpAlive; open?: typeof listening; run?: typeof ssh };

/** The loopback endpoint of the browser on `host`, an ssh name: the tunnel that is up, or a new one. */
export async function tunnel(host: string, io: TunnelIo = {}): Promise<string> {
  const { alive = cdpAlive, open = listening, run = ssh } = io;
  if (!/^[A-Za-z0-9][\w.@-]*$/.test(host)) throw new Error('host is an ssh name, such as one in ~/.ssh/config.');
  const port = tunnelPort(host), origin = `http://127.0.0.1:${port}`;
  if (await alive(origin)) return origin;
  if (!await open(port)) {
    const { code, stderr } = await run(['-f', '-N', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
      '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=5', '-L', `127.0.0.1:${port}:127.0.0.1:${BROWSER_PORT}`, host]);
    const lostRaceToAnotherSession = code !== 0 && await open(port);
    if (code !== 0 && !lostRaceToAnotherSession) throw new OutOfReach(`${host} did not accept ssh (${stderr.trim().split('\n').at(-1) || `exit ${code}`}). A time-out: the PC is off or asleep, turn it on. Any other cause: check this name in ~/.ssh/config.`);
    if (await alive(origin)) return origin;
  }
  throw new OutOfReach(`${host} accepts ssh, but no browser there answers on port ${BROWSER_PORT}. It is closed, or was started without --remote-debugging-port=${BROWSER_PORT}: its owner starts it that way. If the PC fell asleep just now, 15 s later the error says so.`);
}
