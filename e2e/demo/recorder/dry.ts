// The dry run: every step of a flow without a browser, a stack or an account.
import type { Driver, Flow, ViewportName } from './flow';
import { CAPTION_LIMIT, expectedLine, flowProblems, knownIssueLine, nameFor, stepsFor } from './flow';
import { SIGN_IN } from './sign-in';
import type { Finding, SourceCheck } from './sources';
import type { Target } from './target';
import { describe } from './target';

export interface DryLine { step: string; action: string; finding?: Finding }
export interface DryReport { flow: string; viewport: ViewportName; env: string[]; lines: DryLine[]; problems: string[] }

export async function dryRun(flow: Flow, viewport: ViewportName, check: SourceCheck | null): Promise<DryReport> {
  const report: DryReport = { flow: flow.id, viewport, env: ['DEMO_APP_URL (the address of the app)'], lines: [], problems: flowProblems(flow) };
  if (!flow.ownStack) report.env.push('DEMO_HEAD_SHA (the commit the stack was built from, or "checkout")');
  let step = 'sign in';
  let results = 0;
  const kept = new Set<string>();
  const say = (action: string, finding?: Finding) => {
    report.lines.push({ step, action, ...(finding ? { finding } : {}) });
    if (finding?.state === 'missing') report.problems.push(`${step}: ${action} — ${finding.at}`);
  };
  let inTerminal = false;
  let last = '/';
  const point = (action: string, target: Target) => {
    say(`${action} ${describe(target)}`, check?.target(target));
    if (inTerminal) report.problems.push(`${step}: ${action} ${describe(target)}, but the terminal is on screen; open a page first`);
    inTerminal = false;
  };
  const env = (name: string, what: string) => {
    const asked = nameFor(flow, viewport, name);
    if (!kept.has(name) && !report.env.some((one) => one.startsWith(`${asked} (`))) report.env.push(`${asked} (${what})`);
    return `<${name}>`;
  };
  const driver: Driver = {
    viewport, unique: 'dry', env,
    here: () => last,
    async open(route, ready) { inTerminal = false; last = route; say(`open ${route}`, check?.route(route)); point('  until', ready); },
    async click(target) { point('click', target); },
    async fill(target, value) { point(`type "${value}" into`, target); },
    async press(key) { say(`press ${key}`); },
    async type(value) { say(`type "${value}"`); },
    async choose(target, option) { point('open', target); point('  choose', option); },
    async see(target, text) { results += 1; point(text === undefined ? 'see' : `see ${text instanceof RegExp ? text : `"${text}"`} in`, target); },
    async wait(label, target, options = {}) {
      results += 1;
      if (options.press) point('press, whenever it comes up,', options.press);
      point(`wait for ${label}:`, target);
    },
    async offCamera(work) { say('off camera:'); await work(); },
    async keep(name, copy) { kept.add(name); point(`keep as ${name}, from`, copy); },
    async fetch(name, command, options) {
      kept.add(name);
      for (const one of options.env ?? []) env(one, `for the command that finds ${name}`);
      say(`off camera, keep as ${name} from: ${command}`);
    },
    async terminal(title, command, options = {}) {
      if (options.expect || options.until) results += 1;
      if (options.keepAs) kept.add(options.keepAs.name);
      for (const name of options.env ?? []) env(name, `for the command "${title}"`);
      say(`run ${command}`, options.source && check
        ? check.target({ surface: 'repo', by: 'text', name: options.source.words, source: options.source.words, file: options.source.file }) : undefined);
      inTerminal = true;
    },
    async say(caption) { say(`caption "${caption}"`); if (caption.length > CAPTION_LIMIT) report.problems.push(`${step}: caption "${caption}" is longer than one line`); },
  };
  if (flow.account === 'signed-in') {
    await driver.open(SIGN_IN.route, SIGN_IN.email);
    await driver.fill(SIGN_IN.email, env('DEMO_EMAIL', 'the synthetic account'));
    await driver.fill(SIGN_IN.password, env('DEMO_PASSWORD', 'its password'));
    await driver.click(SIGN_IN.submit);
  }
  for (const one of stepsFor(flow, viewport)) {
    step = one.name;
    results = 0;
    say(`caption "${one.caption}"`);
    if (one.knownIssue) say(`caption "${knownIssueLine(one.knownIssue)}"`);
    await one.run(driver);
    say(`caption "${expectedLine(one)}"`);
    if (!results) report.problems.push(`${one.name}: nothing on screen is checked against the expected result`);
  }
  return report;
}

export function printDry(flow: Flow, report: DryReport): string {
  const out = [`${flow.title} (${flow.id}, ${report.viewport}) — dry run, nothing is recorded`];
  let step = '';
  let number = 0;
  for (const line of report.lines) {
    if (line.step !== step) { step = line.step; out.push(`  ${step === 'sign in' ? '-' : (number += 1)} ${step}`); }
    const mark = !line.finding ? '' : line.finding.state === 'found' ? `   [${line.finding.at}]` : `   [${line.finding.state}: ${line.finding.at}]`;
    out.push(`      ${line.action}${mark}`);
  }
  if (flow.stack) out.push('  needs of the stack for a real take:', ...flow.stack.map((one) => `      ${one}`));
  if (report.env.length) out.push('  needs from the environment for a real take:', ...report.env.map((name) => `      ${name}`));
  const count = (state: Finding['state']) => report.lines.filter((line) => line.finding?.state === state).length;
  out.push(`  ${count('found')} found in the source, ${count('missing')} missing, ${count('unchecked')} not checkable here, ${count('made')} made by the flow`);
  for (const problem of report.problems) out.push(`  PROBLEM ${problem}`);
  return out.join('\n');
}
