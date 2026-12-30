// The shape of a demo flow, and the rules a flow keeps so that its video can be followed.
import type { HitKind } from './audit';
import type { Target } from './target';

export type ViewportName = 'desktop' | 'phone';
export const VIEWPORTS: Record<ViewportName, { width: number; height: number }> = {
  desktop: { width: 1440, height: 900 },
  phone: { width: 390, height: 844 },
};

/** What a step may do. The recorder does it in a browser; the dry run prints it and checks its targets. */
export interface Driver {
  readonly viewport: ViewportName;
  /** A short suffix that is new for every take, for names that must not repeat in a workspace. */
  readonly unique: string;
  /** A value from the environment; an account, an address or a model name is never written in a flow. */
  env(name: string, what: string): string;
  /** Opens a page of the app and waits for its first content. */
  open(route: string, ready: Target): Promise<void>;
  /** The address of the page on screen, to come back to it in a later step. */
  here(): string;
  click(target: Target): Promise<void>;
  fill(target: Target, value: string): Promise<void>;
  press(key: string): Promise<void>;
  /** Writes into whatever has the focus, for an editor that is no plain field. */
  type(value: string): Promise<void>;
  /** Opens a select and takes one of its options. */
  choose(target: Target, option: Target): Promise<void>;
  /** The expected result: visible, and holding `text` when given. The take fails when it is not. */
  see(target: Target, text?: string | RegExp): Promise<void>;
  /** A longer wait for a result. The edit shortens it and the caption says so. `press`: a control that may come up
   *  before the result, such as an approval; it is pressed whenever it does. */
  wait(label: string, target: Target, options?: { minutes?: number; text?: string | RegExp; enabled?: boolean; press?: Target }): Promise<void>;
  /** Form filling that the edit cuts to the filled result. */
  offCamera(work: () => Promise<void>): Promise<void>;
  /** Presses a copy button and keeps what it copied under a name, for `env` and for a command. It never gets on
   *  screen or into a file, and the take is not clean if the page shows it. */
  keep(name: string, copy: Target): Promise<void>;
  /** Runs a command off camera and keeps the part of its output that matches, like `keep`: a link from a mailbox. */
  fetch(name: string, command: string, options: { env?: string[]; match: string; minutes?: number }): Promise<void>;
  /** Runs a command during the take and shows its real output in a terminal frame. The frame stays until the flow
   *  opens a page. */
  terminal(title: string, command: string, options?: TerminalOptions): Promise<void>;
  /** One more caption inside the step. */
  say(caption: string): Promise<void>;
}

export interface TerminalOptions {
  /** Environment names the command needs; nothing else of this machine reaches it. */
  env?: string[];
  /** Text in the output that proves the step; it is highlighted. */
  expect?: string;
  /** Keep the command running (a server) once this text has appeared; it is stopped at the end of the take. */
  until?: string;
  minutes?: number;
  /** Keep a part of the output, such as a link with its key, under a name; the frame shows `shown` in its place. */
  keepAs?: { name: string; match: string; shown: string };
  /** The folder of the repository that this command clones, in a flow with `ownStack`. */
  clone?: string;
  /** Where the repository names the command: a path from its root, and the words to look for. */
  source?: { file: string; words: string };
}

export interface Step {
  name: string;
  /** One line under the picture: what is being done. */
  caption: string;
  /** What the viewer should see at the end of the step. */
  expected: string;
  /** Shown on screen and in the manifest. The step may then end without its expected result. */
  knownIssue?: string;
  only?: ViewportName;
  run(d: Driver): Promise<void>;
}

export interface Flow {
  id: string;
  title: string;
  subtitle: string;
  /** `phone` only where the app has a phone layout for every page of the flow. */
  viewports: ViewportName[];
  /** `signed-in`: DEMO_EMAIL signs in before the first frame. `none`: the flow signs up, or needs no account. */
  account: 'signed-in' | 'none';
  /** False for a flow without a model call: its title card then says nothing about models. */
  models?: boolean;
  /** Kinds of text the audit would stop at that this flow shows on purpose, each with its reason. */
  shows?: { kind: HitKind; why: string }[];
  /** The flow installs the stack it shows. The manifest then names the clone, never the checkout of the recorder. */
  ownStack?: true;
  /** Names that a second take cannot use again, such as an address to sign up with. The phone take, which comes after
   *  the desktop one, reads each as `<NAME>_PHONE`. */
  once?: string[];
  /** What the recorded stack must be or have; the dry run prints it. */
  stack?: string[];
  steps: Step[];
  /** Set by DEMO_STEPS, never in a flow. */
  rehearsal?: boolean;
}

export const CAPTION_LIMIT = 92;
const KINDS_A_FLOW_MAY_SHOW: HitKind[] = ['loopback'];

/** Known issues found after the flow was written: DEMO_KNOWN_ISSUES='{"<step name>":"<what is wrong>"}'. */
export function withKnownIssues(flow: Flow, json: string | undefined): Flow {
  if (!json) return flow;
  const issues = JSON.parse(json) as Record<string, string>;
  const unknown = Object.keys(issues).filter((name) => !flow.steps.some((step) => step.name === name));
  if (unknown.length) throw new Error(`DEMO_KNOWN_ISSUES names no step of ${flow.id}: ${unknown.join(', ')}`);
  return { ...flow, steps: flow.steps.map((step) => (issues[step.name] ? { ...step, knownIssue: issues[step.name] } : step)) };
}

/** A rehearsal of some steps: DEMO_STEPS=3,4. Such a take is never clean, because its flow is not complete.
 *  `signIn`: an account is given, so a flow that starts with a sign-up can be rehearsed from a later step. */
export function onlySteps(flow: Flow, value: string | undefined, signIn = false): Flow {
  if (!value) return flow;
  const numbers = value.split(',').map(Number);
  if (numbers.some((number) => !flow.steps[number - 1])) throw new Error(`DEMO_STEPS: ${flow.id} has the steps 1 to ${flow.steps.length}`);
  return { ...flow, rehearsal: true, account: signIn ? 'signed-in' : flow.account, steps: flow.steps.filter((_, index) => numbers.includes(index + 1)) };
}

export function flowProblems(flow: Flow): string[] {
  const problems: string[] = [];
  const line = (where: string, text: string) => {
    if (!text.trim()) problems.push(`${where} is empty`);
    if (text.length > CAPTION_LIMIT) problems.push(`${where} is longer than one line (${text.length} of ${CAPTION_LIMIT})`);
  };
  if (!/^[a-z][a-z0-9-]*$/.test(flow.id)) problems.push(`"${flow.id}" is no flow id`);
  if (!flow.viewports.includes('desktop')) problems.push('every flow is recorded on the desktop');
  if (!flow.steps.length) problems.push('the flow has no steps');
  for (const one of flow.shows ?? []) {
    if (!KINDS_A_FLOW_MAY_SHOW.includes(one.kind)) problems.push(`a flow may not show ${one.kind} on purpose`);
    if (!one.why.trim()) problems.push(`showing ${one.kind} needs a reason`);
  }
  const names = new Set<string>();
  flow.steps.forEach((step, index) => {
    const where = `step ${index + 1}${step.name ? ` (${step.name})` : ''}`;
    if (!step.name.trim()) problems.push(`${where} has no name`);
    if (names.has(step.name)) problems.push(`${where} repeats a name`);
    names.add(step.name);
    line(`${where}: caption`, step.caption);
    line(`${where}: expected result`, expectedLine(step));
    if (step.knownIssue !== undefined) line(`${where}: known issue`, knownIssueLine(step.knownIssue));
  });
  return problems;
}

export const expectedLine = (step: Pick<Step, 'expected'>) => (step.expected.trim() ? `Expected: ${step.expected}` : '');
export const knownIssueLine = (issue: string) => (issue.trim() ? `Known issue: ${issue}` : '');
export const stepsFor = (flow: Flow, viewport: ViewportName) => flow.steps.filter((step) => !step.only || step.only === viewport);

export type Mode = 'real' | 'fixture';

export function requiredEnv(name: string, what: string, env: Record<string, string | undefined> = process.env): string {
  const value = env[name];
  if (!value) throw new Error(`${name} is not set (${what}): addresses and accounts come from the environment only`);
  return value;
}

/** The name under which a take finds a value: its own for the phone, when the value works only once. */
export const nameFor = (flow: Pick<Flow, 'once'>, viewport: ViewportName, name: string) => (viewport === 'phone' && flow.once?.includes(name) ? `${name}_PHONE` : name);

/** Real models unless DEMO_MODE=fixture, and a fixture take always says so on screen. */
export function modeFromEnv(value: string | undefined): Mode {
  if (value === undefined || value === '' || value === 'real') return 'real';
  if (value === 'fixture') return 'fixture';
  throw new Error(`DEMO_MODE is "${value}"; it is real (the default) or fixture`);
}
