import { demoFlow } from '../recorder/define';
import { app, made } from '../recorder/target';

const PROMPTS = 'sections/workbench-v2/FolderView.jsx';
const ACTIONS = 'sections/workbench/createPrompt/promptActions/PromptActions.jsx';
const EVALS = 'sections/evals/EvalsView.jsx';
const EVAL = 'sections/evals/components/EvalDetailPage.jsx';
const BOARDS = 'sections/common/Leaderboards/LeaderboardsList.jsx';
const BOARD = 'sections/common/Leaderboards/LeaderboardBoard.jsx';

demoFlow({
  id: 'prompt-eval',
  title: 'Prompts, evaluations and the leaderboard',
  subtitle: 'Write a prompt, score its answers, and see which model leads.',
  viewports: ['desktop'],
  account: 'signed-in',
  steps: [
    {
      name: 'Write a prompt',
      caption: 'A new prompt starts from scratch with a system and a user message.',
      expected: 'the prompt is saved as a draft',
      async run(d) {
        await d.open('/dashboard/workbench', app.button(PROMPTS, 'Create prompt'));
        await d.click(app.button(PROMPTS, 'Create prompt'));
        await d.click(app.text('sections/workbench-v2/common.js', 'Start from scratch'));
        await d.fill(app.css('components/PromptCards/PromptEditor.jsx', '.ql-editor[contenteditable="true"]', { nth: 1, source: 'Quill' }),
          'Write a two-line reply to a customer whose mug arrived cracked.');
        await d.see(app.text(ACTIONS, 'Run Prompt'));
      },
    },
    {
      name: 'Run it',
      caption: 'The prompt runs on the model that was picked in the editor.',
      expected: 'the answer of the model beside the prompt',
      async run(d) {
        const model = d.env('DEMO_PROMPT_MODEL', 'the model to run, as the picker names it');
        await d.click(app.text('sections/workbench/createPrompt/Playground/ModelContainer.jsx', 'Select Model'));
        await d.click(made(model));
        await d.click(app.text(ACTIONS, 'Run Prompt'));
        await d.wait('the answer', made(d.env('DEMO_PROMPT_ANSWER', 'words that the answer must hold'), { starts: true }));
      },
    },
    {
      name: 'Run an evaluation',
      caption: 'An evaluation scores an answer with a rule that the team wrote.',
      expected: 'the test is completed with a score and a reason',
      async run(d) {
        const name = d.env('DEMO_EVAL', 'name of the evaluation, of this workspace');
        await d.open('/dashboard/evaluations', app.placeholder(EVALS, 'Search'));
        await d.fill(app.placeholder(EVALS, 'Search'), name);
        await d.see(made(name, { role: 'link', starts: true }));
        await d.click(made(name, { role: 'link', starts: true }));
        await d.click(app.css('sections/evals/components/CodeEditor.jsx', '.monaco-editor .view-lines', { source: '<Editor' }));
        await d.press('ControlOrMeta+a');
        await d.type(d.env('DEMO_EVAL_INPUT', 'JSON with a value for every variable of the evaluation'));
        // The page has a second button of this name, which opens the panel.
        await d.click(app.css(EVAL, 'button.MuiButton-root:has-text("Test Evaluation")', { source: '"Test Evaluation"' }));
        await d.wait('the evaluation', app.text(EVAL, 'Test completed'));
      },
    },
    {
      name: 'The leaderboard',
      caption: 'A leaderboard ranks the runs of the team by one measure.',
      expected: 'the models in order, with their scores',
      async run(d) {
        const board = d.env('DEMO_LEADERBOARD', 'name of the prepared leaderboard');
        await d.open('/dashboard/develop/leaderboards', app.testId(BOARDS, 'leaderboards-list'));
        await d.click(made(board));
        await d.see(app.testId(BOARD, 'leaderboard-board'));
        await d.see(app.testId(BOARD, 'leaderboard-counts'));
      },
    },
  ],
});
