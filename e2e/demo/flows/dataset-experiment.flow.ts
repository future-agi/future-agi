import { demoFlow } from '../recorder/define';
import { app, made } from '../recorder/target';

const LIST = 'sections/develop/DevelopView.jsx';
const DETAIL = 'sections/develop-detail/DevelopDetailView.jsx';
const ANSWER = 'sections/develop-detail/ExperimentTab/LeaderboardAnswer.jsx';

demoFlow({
  id: 'dataset-experiment',
  title: 'An experiment from code to page',
  subtitle: 'Two versions of an agent run on one dataset from the SDK; the app shows which one is better.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  steps: [
    {
      name: 'The dataset',
      caption: 'A small dataset with the questions of Acme Support customers.',
      expected: 'the dataset with its rows',
      async run(d) {
        const dataset = d.env('DEMO_DATASET', 'name of the synthetic dataset');
        await d.open('/dashboard/develop', app.textbox(LIST, 'Search datasets'));
        await d.fill(app.textbox(LIST, 'Search datasets'), dataset);
        await d.see(made(dataset, { role: 'link' }));
      },
    },
    {
      name: 'Run the experiment from code',
      caption: 'The script uses the Future AGI SDK and runs both versions on every row.',
      expected: 'the script ends and names the experiment',
      only: 'desktop',
      async run(d) {
        await d.terminal('acme-support', 'python experiment.py',
          { env: ['FI_API_KEY', 'FI_SECRET_KEY', 'FI_BASE_URL', 'OPENAI_BASE_URL', 'OPENAI_API_KEY'], minutes: 20, expect: d.env('DEMO_EXPERIMENT', 'name of the experiment that the script prints') });
      },
    },
    {
      name: 'See it in the app',
      caption: 'The same experiment is on the Experiments tab of the dataset.',
      expected: 'the experiment with one line for each version',
      async run(d) {
        const dataset = d.env('DEMO_DATASET', 'name of the synthetic dataset');
        await d.open('/dashboard/develop', app.textbox(LIST, 'Search datasets'));
        await d.fill(app.textbox(LIST, 'Search datasets'), dataset);
        // By its link: the search marks the same words inside the names of other datasets.
        await d.see(made(dataset, { role: 'link' }));
        await d.click(made(dataset, { role: 'link' }));
        await d.see(made(dataset));
        await d.click(app.tab(DETAIL, 'Experiments'));
        await d.see(made(d.env('DEMO_EXPERIMENT', 'name of the experiment that the script prints')));
      },
    },
    {
      name: 'Which version is better',
      caption: 'The page states the difference between the versions and how sure it is.',
      expected: 'the answer above the table names the better version',
      async run(d) {
        await d.see(app.testId(ANSWER, 'leaderboard-answer'));
      },
    },
  ],
});
