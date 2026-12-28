import { demoFlow } from '../recorder/define';
import { consolePage, madeInConsole } from '../recorder/target';

const FACT = 'Acme Support refunds the item price only, never the shipping.';
const box = consolePage.css('#fx-new-chat-input', { source: 'id={`${testId}-input`}' });

demoFlow({
  id: 'console-memory',
  title: 'Omega Console: memory and learning',
  subtitle: 'A saved fact is used in a later chat, and a taught rule changes how agents answer.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  steps: [
    {
      name: 'Save a fact',
      caption: 'A person writes down one fact for the agents of this workspace.',
      expected: 'the fact is in the list of memories',
      async run(d) {
        await d.open('/dashboard/console/memory', consolePage.testId('fx-memory-add-btn'));
        await d.click(consolePage.testId('fx-memory-add-btn'));
        await d.fill(consolePage.testId('fx-memory-add-input'), FACT);
        await d.click(consolePage.testId('fx-memory-add-save'));
        await d.see(consolePage.testId('fx-memory-facts-list'), FACT);
      },
    },
    {
      name: 'The agent recalls it',
      caption: 'A new chat knows nothing of that page. The question needs the saved fact.',
      expected: 'the answer follows the saved fact: $20, without the $5 for shipping',
      async run(d) {
        await d.open('/dashboard/console/chat', box);
        await d.fill(box, 'A customer paid $20 for a mug and $5 for shipping. The mug is cracked. How much do we refund?');
        await d.click(consolePage.testId('fx-new-chat-send', { source: 'testId={`${testId}-send`}' }));
        await d.wait('the answer', consolePage.testId('fx-chat-answer-actions'));
        await d.see(consolePage.testId('fx-chat-message', { nth: 1 }), '$20');
      },
    },
    {
      name: 'Teach a rule',
      caption: 'Learning holds the rules that people teach and what agents learned from their runs.',
      expected: 'the rule is in force for all agents',
      async run(d) {
        const rule = `Name the receipt in every refund answer (${d.unique}).`;
        await d.open('/dashboard/console/learning', consolePage.testId('fx-rsi-studio'));
        await d.click(consolePage.testId('fx-learning-teach-btn'));
        await d.fill(consolePage.testId('fx-teach-rule-input'), rule);
        await d.click(consolePage.testId('fx-teach-save-btn'));
        await d.see(madeInConsole(rule));
      },
    },
    {
      name: 'The rule at work',
      caption: 'The next answer already follows the rule.',
      expected: 'the answer names the receipt',
      async run(d) {
        await d.open('/dashboard/console/chat', box);
        await d.fill(box, 'Write the refund answer for a cracked mug worth $20.');
        await d.click(consolePage.testId('fx-new-chat-send', { source: 'testId={`${testId}-send`}' }));
        await d.wait('the answer', consolePage.testId('fx-chat-answer-actions'));
        await d.see(consolePage.testId('fx-chat-message', { nth: 1 }), /receipt/i);
      },
    },
  ],
});
