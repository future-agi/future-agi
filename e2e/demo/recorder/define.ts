import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test } from '@playwright/test';
import { dryRun, printDry } from './dry';
import type { Flow, ViewportName } from './flow';
import { flowProblems, modeFromEnv, onlySteps, requiredEnv, withKnownIssues } from './flow';
import { record } from './recorder';
import { SourceCheck } from './sources';

const REPO = fileURLToPath(new URL('../../../', import.meta.url));

/** One take per viewport. Without DEMO_OUT nothing is recorded: the flow is run dry. */
export function demoFlow(given: Flow) {
  const flow = onlySteps(withKnownIssues(given, process.env.DEMO_KNOWN_ISSUES), process.env.DEMO_STEPS, Boolean(process.env.DEMO_EMAIL));
  const only = process.env.DEMO_VIEWPORTS?.split(',') as ViewportName[] | undefined;
  for (const viewport of flow.viewports.filter((name) => !only || only.includes(name))) {
    if (!process.env.DEMO_OUT) {
      test(`${flow.id} ${viewport} (dry)`, async () => {
        const check = process.env.DEMO_SOURCE_CHECK === 'off' ? null
          : new SourceCheck({ repo: REPO, console: process.env.DEMO_CONSOLE_SRC, studio: process.env.DEMO_STUDIO_SRC });
        const report = await dryRun(flow, viewport, check);
        console.log(printDry(flow, report));
        if (process.env.DEMO_DRY_REPORT) writeFileSync(join(process.env.DEMO_DRY_REPORT, `${flow.id}-${viewport}.json`), JSON.stringify(report, null, 2));
        expect(report.problems).toEqual([]);
      });
      continue;
    }
    test(`${flow.id} ${viewport}`, async ({ browser }) => {
      expect(flowProblems(flow)).toEqual([]);
      await record(browser, { flow, viewport, mode: modeFromEnv(process.env.DEMO_MODE), fast: process.env.DEMO_FAST === '1',
        out: join(requiredEnv('DEMO_OUT', 'the folder of the take'), `${flow.id}-${viewport}`) });
    });
  }
}
