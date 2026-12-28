import { demoFlow } from '../recorder/define';
import { app, made } from '../recorder/target';

const HOME = 'sections/simulate/environments/EnvironmentsHome.jsx';
const CATALOG = 'sections/simulate/environments/buildDrawer/DrawerCatalog.jsx';
const PANEL = 'sections/simulate/environments/buildDrawer/starts/ReadyEnvironmentPanel.jsx';
const CUSTOMIZE = 'sections/simulate/environments/buildDrawer/starts/readyEnvironment/CustomizeTab.tsx';
const TABS = 'sections/simulate/environments/workspace/workspaceTabs.constants.ts';

demoFlow({
  id: 'rl-environment',
  title: 'An RL environment and an optimized agent',
  subtitle: 'Build an environment, then let the Agent Learning Kit improve an agent on it.',
  viewports: ['desktop'],
  account: 'signed-in',
  steps: [
    {
      name: 'Start from a ready environment',
      caption: 'Tables, tools, rules and scenarios come ready made; a copy can be changed.',
      expected: 'the world of the environment with its tools',
      async run(d) {
        const world = d.env('DEMO_ENVIRONMENT', 'a ready environment of the catalog');
        // A workspace without environments shows the ways to build one on the page itself.
        await d.open('/dashboard/simulate/environments', app.tab(HOME, 'Personas'));
        await d.wait('the ways to build one', app.text(CATALOG, 'Start from a ready environment'), { press: app.button(HOME, 'Build environment') });
        await d.click(app.button('sections/simulate/environments/buildDrawer/starts/ReadyEnvironmentCard.jsx', `Open ${world}`, { source: 'aria-label={`Open ${world.name}`}' }));
        await d.click(app.tab(PANEL, 'World'));
        await d.see(app.tab(PANEL, 'World'));
      },
    },
    {
      name: 'Make it yours',
      caption: 'One sentence says what should be different in the private copy.',
      expected: 'the copy is being built',
      async run(d) {
        await d.click(app.tab(PANEL, 'Customize'));
        await d.fill(app.label(CUSTOMIZE, 'What should change'), 'Refunds over $500 need a supervisor.');
        await d.click(app.button(CUSTOMIZE, 'Build my copy'));
        await d.wait('the copy', app.tab(TABS, 'Overview'), { minutes: 30 });
      },
    },
    {
      name: 'The scenarios',
      caption: 'Every scenario is a task with a check that says whether the agent passed.',
      expected: 'the scenarios of the new environment',
      async run(d) {
        await d.click(app.tab(TABS, 'Scenarios', { starts: true }));
        await d.see(app.tab(TABS, 'Scenarios', { starts: true }));
      },
    },
    {
      name: 'Optimize with the Agent Learning Kit',
      caption: 'The kit runs the agent on the training tasks and searches for better instructions.',
      expected: 'the score before and after',
      async run(d) {
        await d.terminal('acme-support', 'python optimize.py', {
          env: ['FI_API_KEY', 'FI_SECRET_KEY', 'FI_BASE_URL', 'OPENAI_BASE_URL', 'OPENAI_API_KEY'], minutes: 45,
          expect: d.env('DEMO_OPTIMIZE_RESULT', 'words the script prints with the final score'),
          source: { file: 'README.md', words: 'pip install agent-learning-kit' } });
      },
    },
    {
      name: 'The training run',
      caption: 'Runs that a trainer sends are listed for every environment of the workspace.',
      expected: 'the run with its score',
      async run(d) {
        await d.open('/dashboard/simulate/rl-training', app.testId('sections/simulate/rl-training/RlTrainingPage.jsx', 'rl-training-page'));
        await d.see(made(d.env('DEMO_TRAINING_RUN', 'name of the run that the script reports')));
      },
    },
  ],
});
