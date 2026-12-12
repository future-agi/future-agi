// J00.L7 (HR-JRN-08): read-only engine inventory. Env switches are classified on/off/unset and
// never carried as raw values; processes are reported by command name only (arguments can hold
// credentials). Only read-only Docker verbs are issued, never `compose config`, which expands
// credentials (bin/e2e refuses it).
export const ENGINE_SWITCHES = ['OMEGA_WORKSPACE_DEPLOY_NETNS', 'OMEGA_WORKSPACE_SANDBOX_NETNS'] as const;
export const ENGINE_IMAGES = ['omega-deployment-egress:netns-v1', 'omega-sandbox-egress:local'] as const;
const ENGINE_COMMANDS = /omega-(?:sandbox|deployment|workspace)[a-z-]*engine/;
const READ_ONLY_VERBS: ReadonlySet<string> = new Set(['inspect', 'image', 'top']);
const ON = new Set(['1', 'true', 'yes', 'on']);
const OFF = new Set(['0', 'false', 'no', 'off']);

export interface SwitchRow { name: string; state: 'on' | 'off' | 'unset' }
export interface ImageRow { image: string; present: boolean }
export interface ProcessCensus { processes: number; engines: string[] }
export interface EngineInventory { switches: SwitchRow[]; images: ImageRow[]; census?: ProcessCensus }

export function engineSwitches(env: readonly string[]): SwitchRow[] {
  return ENGINE_SWITCHES.map(name => {
    const entry = env.find(item => item.startsWith(`${name}=`));
    const value = entry?.slice(name.length + 1).trim().toLowerCase();
    return { name, state: value !== undefined && ON.has(value) ? 'on' : value !== undefined && OFF.has(value) ? 'off' : 'unset' };
  });
}

export const engineImagePresence = (tags: readonly string[], wanted: readonly string[] = ENGINE_IMAGES): ImageRow[] =>
  wanted.map(image => ({ image, present: tags.includes(image) }));

export function engineProcessCensus(top: string): ProcessCensus {
  const lines = top.split('\n').map(line => line.trim()).filter(Boolean).slice(1);
  const engines = new Set<string>();
  for (const line of lines) {
    const command = line.split(/\s+/).find(word => ENGINE_COMMANDS.test(word));
    const match = command?.match(ENGINE_COMMANDS);
    if (match) engines.add(match[0]);
  }
  return { processes: lines.length, engines: [...engines].sort() };
}

export function engineViolations(inventory: Pick<EngineInventory, 'switches' | 'images'>): string[] {
  return [...inventory.switches.filter(row => row.state !== 'on').map(row => `switch:${row.name}:${row.state}`),
    ...inventory.images.filter(row => !row.present).map(row => `image:${row.image}:absent`)];
}

/** `docker` runs one read-only Docker command and returns its stdout (lib/managed-mock.ts `docker`). */
export function readEngineInventory(docker: (...args: string[]) => string, container: string): EngineInventory {
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(container)) throw new Error('engine inventory: invalid container name');
  const read = (...args: string[]) => {
    if (!READ_ONLY_VERBS.has(args[0])) throw new Error('engine inventory: only read-only docker verbs');
    return docker(...args);
  };
  // The inspect output holds the container's whole Env. Nothing parsed or thrown here may echo it:
  // JSON.parse errors quote a snippet of their input and a docker wrapper can carry stdout, so every
  // failure on this path is replaced by a fixed message and only on/off/unset leaves the parser.
  let env: string[];
  try {
    const [inspected] = JSON.parse(read('inspect', container)) as { Config?: { Env?: unknown } }[];
    const raw = inspected?.Config?.Env ?? [];
    if (!Array.isArray(raw) || !raw.every(item => typeof item === 'string')) throw new Error('shape');
    env = raw;
  } catch {
    throw new Error('engine inventory: container inspect output unreadable (contents withheld)');
  }
  const images = JSON.parse(read('image', 'inspect', ...ENGINE_IMAGES, '--format', '{{json .RepoTags}}') || '[]') as unknown;
  const tags = Array.isArray(images) ? (images as unknown[]).flat().filter((tag): tag is string => typeof tag === 'string') : [];
  return { switches: engineSwitches(env), images: engineImagePresence(tags),
    census: engineProcessCensus(read('top', container)) };
}
