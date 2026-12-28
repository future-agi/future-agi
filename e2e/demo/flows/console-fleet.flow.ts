import { demoFlow } from '../recorder/define';
import { consolePage, madeInConsole } from '../recorder/target';

const input = (id: string) => consolePage.css(`#${id}-input`, { source: 'id={`${testId}-input`}' });
const send = (id: string) => consolePage.testId(`${id}-send`, { source: 'testId={`${testId}-send`}' });

let chat = '';

demoFlow({
  id: 'console-fleet',
  title: 'Omega Console: an agent at work',
  subtitle: 'The same task in the terminal and in the Console, with an approval in between.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  steps: [
    {
      name: 'First in the terminal',
      caption: 'The Omega command line answers with a model of the gateway.',
      expected: 'the answer is printed in the terminal',
      only: 'desktop',
      async run(d) {
        await d.terminal('acme-support', `omega chat ${JSON.stringify(d.env('DEMO_CLI_TASK', 'a one-line task with a known answer'))}`,
          { env: ['OPENAI_BASE_URL', 'OPENAI_API_KEY'], expect: d.env('DEMO_CLI_ANSWER', 'words the answer must hold') });
      },
    },
    {
      name: 'Describe the agent',
      caption: 'In the Console an agent starts with one sentence about its job.',
      expected: 'a draft with a name, a role and working rules, which can be changed',
      async run(d) {
        await d.open('/dashboard/console/agents/describe', consolePage.testId('fx-describe-form'));
        await d.fill(consolePage.label('What should this agent do?'), 'Answers refund questions of Acme Support customers and writes the decision to a file.');
        await d.click(consolePage.button('Draft it'));
        await d.wait('the draft', consolePage.testId('fx-draft-review'));
        await d.see(consolePage.testId('fx-draft-form'));
      },
    },
    {
      name: 'Create the agent',
      caption: 'Nothing exists until the draft is accepted.',
      expected: 'the page of the new agent',
      async run(d) {
        await d.fill(consolePage.label('Name', { within: consolePage.testId('fx-draft-form') }), `Refund Desk ${d.unique}`);
        await d.click(consolePage.button('Create agent'));
        await d.see(madeInConsole(`Refund Desk ${d.unique}`));
      },
    },
    {
      name: 'Run a task',
      caption: 'The agent gets a task that ends with an action it may not take alone.',
      expected: 'the run waits for a decision',
      async run(d) {
        await d.click(consolePage.button('Chat with', { starts: true }));
        await d.choose(consolePage.testId('fx-pill-model', { source: 'data-testid={`fx-pill-${key}`}' }),
          madeInConsole(d.env('DEMO_MODEL_NAME', 'the gateway model to use, as the Console lists it')));
        await d.fill(input('fx-new-chat'), 'A customer returns a cracked mug worth $25. Decide the refund and save the decision as refund.md.');
        await d.click(send('fx-new-chat'));
        await d.wait('the agent to ask', consolePage.testId('fx-decide'));
        chat = d.here();
      },
    },
    {
      name: 'Approve it in the Inbox',
      caption: 'Everything that waits for a person is in the Inbox, with what the agent wants to do.',
      expected: 'the request moves from Waiting to Decided',
      async run(d) {
        await d.open('/dashboard/console/inbox', consolePage.testId('fx-decide'));
        await d.see(consolePage.testId('fx-decide'));
        await d.click(consolePage.testId('fx-decide-approve'));
        await d.open('/dashboard/console/inbox/decided', madeInConsole(`Refund Desk ${d.unique}`));
        await d.see(madeInConsole(`Refund Desk ${d.unique}`));
      },
    },
    {
      name: 'The result',
      caption: 'Back in the chat the agent has finished its work.',
      expected: 'the answer with the decision on the refund',
      async run(d) {
        await d.open(chat, consolePage.testId('fx-thread'));
        await d.wait('the agent to finish', consolePage.testId('fx-chat-answer-actions'));
        await d.see(consolePage.testId('fx-chat-message', { nth: 1 }), '$25');
      },
    },
  ],
});
