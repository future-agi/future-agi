import { demoFlow } from '../recorder/define';
import { ANSWER, app, consolePage, FINISHED, made, outside, repo } from '../recorder/target';

const CONNECTORS = 'sections/gateway/connectors/IntegrationsSection.jsx';
const FILTER = 'sections/gateway/connectors/components/IntegrationsFilterBar.jsx';
const GRID = 'sections/gateway/connectors/components/IntegrationsGrid.jsx';
const SCOPE = 'sections/gateway/connectors/components/ConnectionScopePicker.jsx';
const FORM = 'sections/gateway/connectors/components/ConnectForm.jsx';
const MINE = 'sections/gateway/connectors/components/MyConnections.jsx';

demoFlow({
  id: 'connected-accounts',
  title: 'Connected accounts and MCP',
  subtitle: 'Connect an app once, choose who may use it, and let an agent work with it.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  once: ['DEMO_EMAIL', 'DEMO_PASSWORD'], // the second person has not connected the app yet
  steps: [
    {
      name: 'Find the app',
      caption: 'Connectors & MCP lists the apps that agents of this workspace can use.',
      expected: 'the app is in the list and not connected yet',
      async run(d) {
        const name = d.env('DEMO_CONNECTOR_NAME', 'the app to connect, as the catalog names it');
        await d.open('/dashboard/gateway/connectors', app.heading(CONNECTORS, 'Connectors & MCP'));
        await d.fill(app.textbox(FILTER, 'Search apps'), name);
        await d.see(made(name));
      },
    },
    {
      name: 'Personal or shared',
      caption: 'Before signing in, the person decides who can use this connection.',
      expected: 'only this person can use it; sharing with the workspace is the other choice',
      async run(d) {
        // The button of an app reads Connect, Sign in to or View details for, by its state and the width of the page.
        const name = d.env('DEMO_CONNECTOR_NAME', 'the app to connect, as the catalog names it');
        await d.click(app.css(GRID, `[data-testid="integrations-grid"] button[aria-label$=" ${name}"]:not([data-testid^="connector-usage"])`,
          { source: 'data-testid="integrations-grid"' }));
        await d.see(app.testId(SCOPE, 'connection-scope-picker'));
        await d.see(app.testId(SCOPE, 'connection-scope-option-workspace', { source: 'connection-scope-option-${option.id}' }));
        await d.click(app.testId(SCOPE, 'connection-scope-option-personal', { source: 'connection-scope-option-${option.id}' }));
        await d.see(app.testId(SCOPE, 'connection-scope-option-personal', { source: 'connection-scope-option-${option.id}' }), 'Just for me');
      },
    },
    {
      name: 'Sign in at the app',
      caption: 'The sign-in happens on the page of the app. Future AGI never sees the password.',
      expected: 'the connection of this person is listed under Your accounts',
      async run(d) {
        await d.click(app.testId(FORM, 'connect-primary-submit'));
        // The app leaves for the vendor when its own calls are done, and the vendor sends the browser back to a page
        // that says how it ended. Going on before that page would break the sign-in off.
        await d.offCamera(() => d.wait('the sign-in at the app', repo.heading('futureagi/agentcc/views/mcp_connect.py', 'Account saved'),
          { press: outside('role', d.env('DEMO_OAUTH_APPROVE', 'the words on the approve button of the app'), { role: 'button' }) }));
        await d.open('/dashboard/gateway/connectors', app.testId(MINE, 'my-connections'));
        await d.see(app.testId(MINE, 'my-connections'), d.env('DEMO_CONNECTOR_NAME', 'the app to connect, as the catalog names it'));
      },
    },
    {
      name: 'Use a tool from the Console',
      caption: 'In Omega Console the agent is asked for something only the connected app knows.',
      expected: 'the answer uses the result of the connected app',
      async run(d) {
        await d.open('/dashboard/console/chat', consolePage.css('#fx-new-chat-input', { source: 'id={`${testId}-input`}' }));
        await d.fill(consolePage.css('#fx-new-chat-input', { source: 'id={`${testId}-input`}' }), d.env('DEMO_CONNECTOR_QUESTION', 'a question that needs one tool of the app'));
        await d.click(consolePage.testId('fx-new-chat-send', { source: 'testId={`${testId}-send`}' }));
        await d.wait('the agent to work with the app', FINISHED, { press: consolePage.testId('fx-decide-approve') });
        await d.see(ANSWER, d.env('DEMO_CONNECTOR_ANSWER', 'words of the synthetic record that the answer must hold'));
      },
    },
  ],
});
