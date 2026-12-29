import { spawn } from 'node:child_process';
import type { ChildProcess } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

export interface CommandRun { output: string; code: number | null }
type Env = Record<string, string | undefined>;

// A small width, so that the lines of a tool that asks for it fit the terminal frame.
const PLAIN = { TERM: 'dumb', NO_COLOR: '1', COLUMNS: '110', LANG: 'C.UTF-8' };

/** Commands of one take. They run in a folder of their own, which is also their home folder, and see only the
 *  environment names a step asks for. */
export class Terminal {
  private folder: string;
  private running: ChildProcess[] = [];
  private source: Env;
  private kept: Env;

  constructor(source: Env = process.env, kept: Env = {}) {
    this.source = source;
    this.kept = kept;
    this.folder = source.DEMO_TERMINAL_DIR || mkdtempSync(join(tmpdir(), 'demo-'));
  }

  run(command: string, options: { env?: string[]; until?: string; seconds: number }): Promise<CommandRun> {
    const env: Record<string, string> = { ...PLAIN, PATH: this.source.PATH ?? '/usr/bin:/bin', HOME: this.folder };
    for (const name of options.env ?? []) {
      const value = this.kept[name] ?? this.source[name];
      if (!value) throw new Error(`the command needs ${name} from the environment`);
      env[name] = value;
    }
    const child = spawn('bash', ['-c', command], { cwd: this.folder, env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    this.running.push(child);
    return new Promise((done, fail) => {
      let output = '';
      const clean = () => output.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, '').replace(/^.*\r(?!\n)/gm, '').replace(/\r/g, '').trimEnd();
      const timer = setTimeout(() => { this.kill(child); fail(new Error(`"${command}" did not finish in ${options.seconds} s:\n${clean().slice(-800)}`)); }, options.seconds * 1000);
      const read = (chunk: Buffer) => {
        output += chunk.toString();
        if (options.until && clean().includes(options.until)) { clearTimeout(timer); done({ output: clean(), code: null }); }
      };
      child.stdout.on('data', read);
      child.stderr.on('data', read);
      child.on('error', (error) => { clearTimeout(timer); fail(error); });
      child.on('close', (code) => {
        clearTimeout(timer);
        if (options.until && !clean().includes(options.until)) fail(new Error(`"${command}" ended before "${options.until}" appeared:\n${clean().slice(-800)}`));
        else done({ output: clean(), code });
      });
    });
  }

  private kill(child: ChildProcess) {
    try { if (child.pid) process.kill(-child.pid, 'SIGTERM'); } catch { /* it has ended */ }
  }

  close() {
    for (const child of this.running) this.kill(child);
    if (!this.source.DEMO_TERMINAL_DIR) rmSync(this.folder, { recursive: true, force: true });
  }
}
