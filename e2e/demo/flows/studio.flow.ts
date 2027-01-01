import { demoFlow } from '../recorder/define';
import { app } from '../recorder/target';

const FORM = 'sections/omega/studio/ConnectForm.jsx';
const VIEW = 'sections/omega/studio/StudioConnectedView.jsx';

demoFlow({
  id: 'studio',
  title: 'Omega Studio',
  subtitle: 'Run and debug an Omega project on your computer, right inside Future AGI.',
  viewports: ['desktop'],
  account: 'signed-in',
  shows: [{ kind: 'loopback', why: 'Studio runs on the viewer\'s own computer' }],
  steps: [
    {
      name: 'Start the project',
      caption: 'omega dev starts Studio for a project and prints a link with its own key.',
      expected: 'the terminal shows that Studio is running',
      async run(d) {
        await d.terminal('my-agent', 'omega init app && cd app && npm install --silent && omega dev --no-open --embed-origin "$DEMO_APP_URL"',
          { env: ['DEMO_APP_URL'], until: '127.0.0.1', keepAs: { name: 'DEMO_STUDIO_LINK', match: 'http://127\\.0\\.0\\.1:\\d+/#t=\\S+', shown: 'http://127.0.0.1 (link with its key, not shown)' } });
      },
    },
    {
      name: 'Connect it',
      caption: 'The link goes into the Studio page. The project stays on this computer.',
      expected: 'the page says Connected',
      async run(d) {
        await d.open('/dashboard/studio', app.testId(FORM, 'studio-connect-input'));
        await d.offCamera(async () => {
          await d.fill(app.testId(FORM, 'studio-connect-input'), d.env('DEMO_STUDIO_LINK', 'kept from the terminal'));
          await d.click(app.testId(FORM, 'studio-connect-submit'));
          await d.wait('the connection', app.testId(VIEW, 'studio-connected'));
        });
        await d.see(app.testId(VIEW, 'studio-status'), 'Connected');
      },
    },
    {
      name: 'Studio in the page',
      caption: 'The project opens with its agents, runs and settings.',
      expected: 'Studio itself, framed in the page',
      async run(d) {
        await d.see(app.css(VIEW, 'iframe[title="Omega Studio"]', { source: 'title="Omega Studio"' }));
      },
    },
  ],
});
