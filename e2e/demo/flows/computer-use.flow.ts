import { demoFlow } from '../recorder/define';
import { consolePage } from '../recorder/target';

demoFlow({
  id: 'computer-use',
  title: 'Omega Console: computer use',
  subtitle: 'An agent works on its own computer while a person watches and can take over.',
  viewports: ['desktop'],
  account: 'signed-in',
  steps: [
    {
      name: 'Give the agent a computer',
      caption: 'The chat gets a computer of its own for this task.',
      expected: 'the agent starts working and the chat shows its computer',
      async run(d) {
        const box = consolePage.css('#fx-new-chat-input', { source: 'id={`${testId}-input`}' });
        await d.open('/dashboard/console/chat', box);
        await d.fill(box, d.env('DEMO_COMPUTER_TASK', 'a task on a public or synthetic page that needs the desktop'));
        await d.click(consolePage.testId('fx-new-chat-send', { source: 'testId={`${testId}-send`}' }));
        await d.wait('the computer to start', consolePage.testId('fx-header-computer-pill'));
      },
    },
    {
      name: 'Watch it work',
      caption: 'The live view shows what the agent sees and does.',
      expected: 'the desktop of the agent, moving with its steps',
      async run(d) {
        await d.click(consolePage.testId('fx-header-computer-pill'));
        await d.wait('the live view', consolePage.testId('fx-lc-view-desktop'));
        await d.see(consolePage.testId('fx-live-computer'));
      },
    },
    {
      name: 'Take over',
      caption: 'A person can take the controls at any time; the agent waits.',
      expected: 'the bar that says who is in control, with a way to hand back',
      async run(d) {
        await d.click(consolePage.testId('fx-lc-take-control'));
        await d.see(consolePage.testId('fx-lc-takeover-bar'));
      },
    },
    {
      name: 'Hand back and finish',
      caption: 'After the hand-back the agent goes on from what it now sees.',
      expected: 'the finished answer of the agent',
      async run(d) {
        await d.click(consolePage.testId('fx-lc-handback-btn'));
        await d.wait('the agent to finish', consolePage.testId('fx-chat-answer-actions'), { minutes: 15 });
        await d.see(consolePage.testId('fx-chat-message', { nth: 1 }), d.env('DEMO_COMPUTER_ANSWER', 'words the finished answer must hold'));
      },
    },
  ],
});
