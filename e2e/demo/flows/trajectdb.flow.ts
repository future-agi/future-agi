import { demoFlow } from '../recorder/define';
import { consolePage } from '../recorder/target';

demoFlow({
  id: 'trajectdb',
  title: 'TrajectDB quickstart',
  subtitle: 'Store the path an agent took, ask questions about it, and see it again in the Console.',
  viewports: ['desktop'],
  account: 'signed-in',
  shows: [{ kind: 'loopback', why: 'the quickstart database runs on the viewer\'s own machine' }],
  steps: [
    {
      name: 'Start it',
      caption: 'The database starts with the command from its quickstart.',
      expected: 'the database is ready',
      async run(d) {
        await d.terminal('quickstart', d.env('DEMO_TRAJECTDB_START', 'the start command of the published quickstart'),
          { until: d.env('DEMO_TRAJECTDB_READY', 'words it prints when it is ready') });
      },
    },
    {
      name: 'Write and ask',
      caption: 'The quickstart script stores one agent run and asks for its failed steps.',
      expected: 'the failed step of the run',
      async run(d) {
        await d.terminal('quickstart', 'python quickstart.py', { expect: d.env('DEMO_TRAJECTDB_ANSWER', 'words the script prints') });
      },
    },
    {
      name: 'The same in the Console',
      caption: 'Replay & Traces in Omega Console is powered by TrajectDB.',
      expected: 'past runs, step by step',
      async run(d) {
        await d.open('/dashboard/console/memory', consolePage.testId('fx-fleet-memory-tab-trajectdb'));
        await d.click(consolePage.testId('fx-fleet-memory-tab-trajectdb'));
        await d.see(consolePage.testId('fx-tdb-panel'));
        await d.see(consolePage.testId('fx-tdb-count'));
      },
    },
  ],
});
