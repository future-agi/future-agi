import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { E2E } from './env';

export interface BackendPythonOptions {
  /** Python source to execute; provide either `code` or `scriptPath`. */
  code?: string;
  /** Host path to a Python script to execute. */
  scriptPath?: string;
  /** Filename reported as `__file__` and `sys.argv[0]` inside Python. */
  filename?: string;
  /** Extra CLI arguments passed as `sys.argv[1:]`. */
  argv?: string[];
  /** Environment variables injected for this execution only. */
  env?: Record<string, string>;
  /** UTF-8 string delivered to stdin. */
  stdin?: string;
  /** Working directory inside the backend container (default `/app/backend`). */
  cwd?: string;
  /** Execution timeout in milliseconds (default 60_000). */
  timeoutMs?: number;
  /** Explicit backend container for docker-exec fallback. */
  container?: string;
  /** Override API base URL (default `E2E.apiUrl`). */
  apiUrl?: string;
}

export interface BackendPythonResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  timedOut: boolean;
  via: 'warm-exec' | 'docker-exec';
}

type DockerRow = [name: string, ports: string, project: string, service: string];

const CONTAINER_FORMAT =
  '{{.Names}}\t{{.Ports}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}';
const MAX_BUFFER = 16 * 1024 * 1024;
const DEFAULT_TIMEOUT_MS = 60_000;
const DAEMON_START_HEADROOM_S = 60;
const CURL_EXIT_COULDNT_CONNECT = 7;

const unavailableWarmExecUrls = new Set<string>();

function runningContainers(): string {
  return execFileSync('docker', ['ps', '--format', CONTAINER_FORMAT], { encoding: 'utf-8' });
}

/**
 * Names the backend container to seed through.
 *
 * Distributed, Standalone and attached stacks can coexist, so a guessed
 * container name can seed the wrong database or name a service that does not
 * exist. Resolve the Postgres publishing E2E_PG_URL's port, then require one
 * running backend/app service with that exact compose-project label. Docker
 * names (including custom names and replica suffixes) are not scope evidence.
 */
export function resolveBackendContainer(
  pgUrl = E2E.pgUrl,
  override = process.env.SIMULATE_SEED_CONTAINER,
  listContainers: () => string = runningContainers,
): string {
  if (override) return override;

  const pgPort = new URL(pgUrl).port || '5432';
  const rows = listContainers().trim().split('\n').filter(Boolean)
    .map((line) => line.split('\t') as DockerRow);
  const postgres = rows.filter(([, ports, , service]) =>
    service === 'postgres' && (ports ?? '').includes(`:${pgPort}->`));
  if (postgres.length !== 1 || !postgres[0][2]) {
    throw new Error(
      `simulate seed: expected exactly one running compose Postgres on port ${pgPort} `
      + '(from E2E_PG_URL) with a project label. Bring the stack up, or set '
      + 'SIMULATE_SEED_CONTAINER to the backend container to seed through.',
    );
  }

  const project = postgres[0][2];
  const runtimes = rows.filter(([name, , candidateProject, service]) =>
    name && candidateProject === project && (service === 'backend' || service === 'app'));
  if (runtimes.length !== 1) {
    throw new Error(
      `simulate seed: Postgres on port ${pgPort} belongs to compose project "${project}", but `
      + `expected exactly one running backend/app service, found ${runtimes.length}. `
      + 'Set SIMULATE_SEED_CONTAINER to override.',
    );
  }
  return runtimes[0][0];
}

export function resetWarmExecCacheForTest(): void {
  unavailableWarmExecUrls.clear();
}

function shouldUseWarmExec(apiUrl: string, explicitContainer?: string): boolean {
  if (process.env.E2E_WARM_EXEC === '0') return false;
  if (explicitContainer || process.env.SIMULATE_SEED_CONTAINER) return false;
  if (unavailableWarmExecUrls.has(apiUrl)) return false;
  return true;
}

interface WarmExecResponse {
  exit_code: number;
  stdout: string;
  stderr: string;
  timed_out?: boolean;
}

function tryWarmExec(
  apiUrl: string,
  payload: {
    code: string;
    filename: string;
    argv: string[];
    env: Record<string, string>;
    stdin: string;
    cwd: string;
    timeout_s: number;
  },
): BackendPythonResult | null {
  const endpoint = `${apiUrl}/e2e/warm-exec/`;
  const maxTimeSec = Math.max(15, Math.ceil(payload.timeout_s) + DAEMON_START_HEADROOM_S);
  let raw: string;
  try {
    raw = execFileSync(
      'curl',
      [
        '-sS',
        '--noproxy', '*',
        '--connect-timeout', '5',
        '--max-time', String(maxTimeSec),
        '-X', 'POST',
        '-H', 'Content-Type: application/json',
        '-H', 'Connection: close',
        '--data-binary', '@-',
        '-w', '\n%{http_code}',
        endpoint,
      ],
      {
        input: JSON.stringify(payload),
        encoding: 'utf-8',
        maxBuffer: MAX_BUFFER,
        timeout: (maxTimeSec + 10) * 1000,
      },
    );
  } catch (err) {
    const status = (err as { status?: number | null }).status;
    // Only CURLE_COULDNT_CONNECT (exit 7) guarantees zero bytes were sent to
    // the backend. Any post-connect failure (timeout 28, reset, ENOBUFS) must
    // throw instead of falling back and risking double-executing a mutation.
    if (status === CURL_EXIT_COULDNT_CONNECT) {
      process.stderr.write(
        `backend-python: could not connect to ${endpoint} (curl exit 7); falling back to docker exec\n`,
      );
      return null;
    }
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(`backend-python (${payload.filename}) warm-exec transport failed: ${msg}`);
  }

  const sep = raw.lastIndexOf('\n');
  if (sep < 0) {
    throw new Error(`backend-python (${payload.filename}): warm-exec returned malformed response`);
  }
  const body = raw.slice(0, sep);
  const status = Number(raw.slice(sep + 1).trim());

  if (status === 404 || status === 405) {
    unavailableWarmExecUrls.add(apiUrl);
    return null;
  }
  if (status !== 200) {
    throw new Error(
      `backend-python (${payload.filename}): warm-exec returned HTTP ${status}: ${body.slice(0, 300)}`,
    );
  }

  let parsed: WarmExecResponse;
  try {
    parsed = JSON.parse(body) as WarmExecResponse;
  } catch {
    throw new Error(`backend-python (${payload.filename}): warm-exec returned non-JSON body`);
  }
  if (typeof parsed.exit_code !== 'number') {
    throw new Error(`backend-python (${payload.filename}): warm-exec returned malformed envelope`);
  }
  if (parsed.exit_code !== 0) {
    const detail = [parsed.stderr, parsed.stdout].filter(Boolean).join('\n').trim();
    throw new Error(
      `backend-python (${payload.filename}) exited with status ${parsed.exit_code}`
      + `${parsed.timed_out ? ' (timed out)' : ''}${detail ? `:\n${detail}` : ''}`,
    );
  }
  return {
    exitCode: 0,
    stdout: parsed.stdout ?? '',
    stderr: parsed.stderr ?? '',
    timedOut: Boolean(parsed.timed_out),
    via: 'warm-exec',
  };
}

function runDockerExec(
  code: string,
  scriptPath: string | undefined,
  filename: string,
  argv: string[],
  env: Record<string, string>,
  stdin: string,
  cwd: string,
  timeoutMs: number,
  explicitContainer?: string,
): BackendPythonResult {
  const container = explicitContainer ?? resolveBackendContainer();
  const suffix = `${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`;
  const remoteName = `e2e-seed-${suffix}-${basename(filename).replace(/[^a-zA-Z0-9._-]/g, '_') || 'script.py'}`;
  const remotePath = `/tmp/${remoteName}`;
  let tempDir: string | null = null;
  let localPath = scriptPath;
  try {
    if (!localPath) {
      tempDir = mkdtempSync(join(tmpdir(), 'e2e-backend-py-'));
      localPath = join(tempDir, 'script.py');
      writeFileSync(localPath, code, 'utf-8');
    }
    execFileSync('docker', ['cp', localPath, `${container}:${remotePath}`], { encoding: 'utf-8' });
    const execArgs = [
      'exec',
      ...(stdin ? ['-i'] : []),
      '-w', cwd,
      '-e', 'PYTHONPATH=/app/backend',
      '-e', 'E2E_DISABLE_DB_POOL=1',
      ...Object.entries(env).flatMap(([key, value]) => ['-e', `${key}=${value}`]),
      container,
      'python',
      remotePath,
      ...argv,
    ];
    const stdout = execFileSync('docker', execArgs, {
      encoding: 'utf-8',
      input: stdin || undefined,
      timeout: timeoutMs,
      maxBuffer: MAX_BUFFER,
    });
    return { exitCode: 0, stdout, stderr: '', timedOut: false, via: 'docker-exec' };
  } finally {
    if (tempDir) rmSync(tempDir, { recursive: true, force: true });
  }
}

/**
 * Runs a Python script in the E2E backend environment.
 *
 * Uses the pre-forked warm Django runner (`POST /e2e/warm-exec/`) when
 * available (~50-300 ms) and falls back to `docker exec` only when disabled via
 * `E2E_WARM_EXEC=0`, when an explicit container (`container` /
 * `SIMULATE_SEED_CONTAINER`) is targeted, when the route is not mounted
 * (404/405), or when `curl` cannot connect (exit 7). Post-dispatch errors throw
 * instead of falling back to avoid double-executing mutations.
 */
export function runBackendPython(opts: BackendPythonOptions): BackendPythonResult {
  const code = opts.code ?? (opts.scriptPath ? readFileSync(opts.scriptPath, 'utf-8') : '');
  if (!code) throw new Error('runBackendPython requires either code or scriptPath');

  const filename = opts.filename ?? (opts.scriptPath ? `/tmp/${basename(opts.scriptPath)}` : '<e2e-seed>');
  const argv = opts.argv ?? [];
  const env = opts.env ?? {};
  const stdin = opts.stdin ?? '';
  const cwd = opts.cwd ?? '/app/backend';
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const apiUrl = (opts.apiUrl ?? E2E.apiUrl).replace(/\/$/, '');

  if (shouldUseWarmExec(apiUrl, opts.container)) {
    const warm = tryWarmExec(apiUrl, {
      code,
      filename,
      argv,
      env,
      stdin,
      cwd,
      timeout_s: timeoutMs / 1000,
    });
    if (warm !== null) return warm;
  }

  return runDockerExec(code, opts.scriptPath, filename, argv, env, stdin, cwd, timeoutMs, opts.container);
}

/** Runs a backend Python seed script and parses the last JSON line from stdout. */
export function runBackendPythonJson<T = unknown>(opts: BackendPythonOptions): T {
  const { stdout } = runBackendPython(opts);
  const lastLine = stdout.trim().split('\n').pop() ?? '';
  return JSON.parse(lastLine) as T;
}
