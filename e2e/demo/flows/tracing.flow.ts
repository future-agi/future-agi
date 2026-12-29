import { demoFlow } from '../recorder/define';
import { app, made } from '../recorder/target';

const HEADER = 'components/traceDetail/DrawerHeader.jsx';

demoFlow({
  id: 'tracing',
  title: 'Tracing with traceAI',
  subtitle: 'An app without a line of tracing code sends its first trace to Observe.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  steps: [
    {
      name: 'Run the app',
      caption: 'fi-instrument starts the app as it is; the libraries it uses are traced.',
      expected: 'the app prints its answer as before',
      only: 'desktop',
      async run(d) {
        await d.terminal('acme-support', 'fi-instrument python app.py', {
          env: ['FI_API_KEY', 'FI_SECRET_KEY', 'FI_BASE_URL', 'FI_TRACES_URL', 'FI_PROJECT_NAME', 'OPENAI_BASE_URL', 'OPENAI_API_KEY'],
          expect: d.env('DEMO_APP_ANSWER', 'words that app.py prints'), source: { file: 'README.md', words: 'fi-instrument python app.py' } });
      },
    },
    {
      name: 'The project in Observe',
      caption: 'The project appears under Tracing with its first trace.',
      expected: 'the project of the app in the list',
      async run(d) {
        const project = d.env('FI_PROJECT_NAME', 'the project name the app sends');
        await d.open('/dashboard/observe', made(project));
        await d.see(made(project));
      },
    },
    {
      name: 'One trace',
      caption: 'A trace shows every call of one request with input, output, tokens and time.',
      expected: 'the model call inside the trace, with its answer',
      async run(d) {
        await d.click(made(d.env('FI_PROJECT_NAME', 'the project name the app sends')));
        await d.click(made(d.env('DEMO_TRACE', 'name of the trace that the app sends')));
        await d.see(app.button(HEADER, 'Copy Trace ID'));
        await d.see(app.label('components/traceDetail/TraceTreeV2.jsx', 'Trace Tree'), d.env('DEMO_SPAN', 'name of the model call in the trace'));
      },
    },
  ],
});
