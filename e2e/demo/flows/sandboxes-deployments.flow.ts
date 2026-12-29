import { demoFlow } from '../recorder/define';
import { app } from '../recorder/target';

const LIST = 'sections/omega/sandboxes/SandboxesListPage.jsx';
const DRAWER = 'sections/omega/sandboxes/create/CreateSandboxDrawer.jsx';
const RUN = 'sections/omega/sandboxes/detail/RunTab.jsx';
const OUTPUT = 'sections/omega/sandboxes/detail/RunOutput.jsx';
const SAMPLE = 'sections/omega/deployments/new/SampleProject.jsx';
const WIZARD = 'sections/omega/deployments/DeploymentNewPage.jsx';
const DEPLOY = 'sections/omega/deployments/new/DeployStep.jsx';
const DETAIL = 'sections/omega/deployments/DeploymentDetailPage.jsx';
const TEST = 'sections/omega/deployments/detail/TestAgent.jsx';

demoFlow({
  id: 'sandboxes-deployments',
  title: 'Sandboxes and Deployments',
  subtitle: 'Run code in an isolated sandbox, then deploy an agent and read its traces.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  steps: [
    {
      name: 'Create a sandbox',
      caption: 'A sandbox starts from a template, with its size and its network rules in one form.',
      expected: 'the page of the running sandbox',
      async run(d) {
        const name = `data-cleanup-${d.unique}`;
        await d.open('/dashboard/sandboxes', app.testId(LIST, 'new-sandbox'));
        await d.click(app.testId(LIST, 'new-sandbox'));
        await d.fill(app.testId('sections/omega/sandboxes/create/CreateSandboxForm.jsx', 'create-name'), name);
        await d.see(app.testId(DRAWER, 'create-summary'));
        await d.click(app.testId(DRAWER, 'create-submit'));
        await d.wait('the sandbox to start', app.testId('sections/omega/sandboxes/SandboxDetailPage.jsx', 'tab-run', { source: 'data-testid={`tab-${key}`}' }));
        await d.see(app.heading('sections/omega/sandboxes/SandboxDetailPage.jsx', name, { source: 'title={sandbox.name}' }));
      },
    },
    {
      name: 'Run a command',
      caption: 'Commands run inside the sandbox and return their output and exit code.',
      expected: 'the output of the command',
      async run(d) {
        await d.click(app.testId('sections/omega/sandboxes/SandboxDetailPage.jsx', 'tab-run', { source: 'data-testid={`tab-${key}`}' }));
        await d.fill(app.testId(RUN, 'run-command'), 'python3 -c "print(sum(range(101)))"');
        await d.click(app.testId(RUN, 'run-submit'));
        await d.see(app.testId(OUTPUT, 'run-output'), '5050');
        await d.see(app.testId(OUTPUT, 'run-status'));
      },
    },
    {
      name: 'Choose what to deploy',
      caption: 'The sample agent is TypeScript and needs no model key.',
      expected: 'the files of the bundle, checked before anything is sent',
      async run(d) {
        await d.open('/dashboard/deployments/new', app.testId(SAMPLE, 'sample-project'));
        await d.click(app.testId(SAMPLE, 'sample-use'));
        await d.see(app.testId('sections/omega/deployments/new/SourceStep.jsx', 'bundle-summary'));
        await d.click(app.testId(WIZARD, 'wizard-continue'));
      },
    },
    {
      name: 'Deploy the agent',
      caption: 'A name, tracing on, and a last look at the settings before the build starts.',
      expected: 'the deployment is live and has its own address',
      async run(d) {
        await d.fill(app.testId('sections/omega/deployments/new/SettingsStep.jsx', 'deployment-name'), `support-agent-${d.unique}`);
        await d.see(app.testId('sections/omega/deployments/new/TracingField.jsx', 'tracing-field'));
        await d.click(app.testId(WIZARD, 'wizard-continue'));
        await d.see(app.testId(DEPLOY, 'deploy-review'));
        await d.click(app.testId(DEPLOY, 'deploy-submit'));
        await d.wait('the build and the start', app.testId(DEPLOY, 'view-deployment'), { minutes: 15 });
        await d.click(app.testId(DEPLOY, 'view-deployment'));
        await d.see(app.testId(DETAIL, 'deployment-live-status'), 'Live');
      },
    },
    {
      name: 'Send it a request',
      caption: 'The Test panel calls the live agent from its own page.',
      expected: 'the call succeeded and shows the answer of the agent',
      async run(d) {
        await d.click(app.testId(DETAIL, 'deployment-test-endpoint-btn'));
        await d.fill(app.label(TEST, 'Input'), 'Where is order A-1042?');
        await d.click(app.testId(TEST, 'deployment-invoke-submit'));
        await d.wait('the answer', app.testId(TEST, 'test-result'));
        await d.see(app.testId(TEST, 'test-result'), 'Succeeded');
        await d.click(app.button(TEST, 'Close'));
      },
    },
    {
      name: 'Its trace',
      caption: 'Every call of the deployed agent is recorded in Observe.',
      expected: 'the call under Traces & Runs',
      async run(d) {
        await d.click(app.testId(DETAIL, 'tab-runs', { source: 'data-testid={`tab-${key}`}' }));
        await d.wait('the trace to arrive', app.testId('sections/omega/deployments/detail/runs/RunTraces.jsx', 'run-traces'));
        await d.see(app.testId('sections/omega/deployments/detail/runs/RunTraces.jsx', 'run-traces'));
      },
    },
  ],
});
