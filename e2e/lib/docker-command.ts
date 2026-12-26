import childProcess, { type ExecFileSyncOptions } from 'node:child_process';
import { constants } from 'node:os';

export class DockerTimeoutError extends Error {}

// Deadlines kill the local Docker client; they do not guarantee the in-container process has stopped.
/** Use an operation label rather than argv: seed arguments can contain private fixture data. */
export function runDocker(operation: string, args: string[], options: Pick<ExecFileSyncOptions,
  'timeout' | 'input' | 'maxBuffer' | 'stdio' | 'env'> & { privateDiagnostics?: boolean } = {}): string {
  const { timeout = 120_000, privateDiagnostics, ...io } = options;
  try {
    return childProcess.execFileSync('docker', args, { ...io, encoding: 'utf8', timeout, killSignal: 'SIGKILL' });
  } catch (cause) {
    if ((cause as NodeJS.ErrnoException)?.code !== 'ETIMEDOUT') {
      if (privateDiagnostics) {
        const failure = (cause ?? {}) as { status?: unknown; signal?: unknown };
        const status = Number.isInteger(failure.status) ? failure.status : 'unknown';
        const signal = typeof failure.signal === 'string' && Object.hasOwn(constants.signals, failure.signal) ? failure.signal : 'unknown';
        throw new Error(`${operation} failed (status=${status}, signal=${signal})`);
      }
      throw cause;
    }
    // Docker's error carries argv and partial stdout (e.g. a signed link or a container environment).
    const diagnostic = privateDiagnostics ? new Error('spawnSync docker ETIMEDOUT') : cause;
    throw new DockerTimeoutError(`${operation} timed out after ${timeout} ms`, { cause: diagnostic });
  }
}

/** Some probes use an ordinary nonzero exit as evidence. Never return a timeout as an exit code. */
export function runDockerAsync(operation: string, args: string[], { timeout = 30_000, maxBuffer = 2 * 1024 * 1024,
  input, acceptExit }: { timeout?: number; maxBuffer?: number; input?: string; acceptExit?: (code: number) => boolean } = {}
): Promise<{ code: number; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    let inputFailed = false;
    const child = childProcess.execFile('docker', args, { timeout, killSignal: 'SIGKILL', encoding: 'utf8', maxBuffer }, (error, stdout, stderr) => {
      if (error?.killed && error.signal === 'SIGKILL' && !error.code) {
        reject(new DockerTimeoutError(`${operation} timed out after ${timeout} ms`));
      } else if (inputFailed || (error && !(typeof error.code === 'number' && acceptExit?.(error.code)))) {
        reject(new Error(`${operation} failed`)); // Do not expose argv, environment or partial output.
      } else {
        resolve({ code: Number(error?.code ?? 0), stdout, stderr });
      }
    });
    if (input !== undefined) {
      child.stdin!.on('error', () => { inputFailed = true; });
      child.stdin!.end(input);
    }
  });
}
