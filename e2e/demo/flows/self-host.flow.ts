import { demoFlow } from '../recorder/define';
import { ROLE_QUESTION, setUpWorkspace, SIGN_IN } from '../recorder/sign-in';

demoFlow({
  id: 'self-host',
  title: 'Self-hosted in one command',
  subtitle: 'The open-source stack on your own machine, from the clone to the first page.',
  viewports: ['desktop'],
  account: 'none',
  models: false,
  ownStack: true,
  shows: [{ kind: 'loopback', why: 'a self-hosted install answers on the address of the viewer\'s own machine' }],
  steps: [
    {
      name: 'Get the code',
      caption: 'The repository is public. Docker is the only thing it needs.',
      expected: 'the clone is done',
      async run(d) {
        await d.terminal('your machine', 'git clone --depth 1 https://github.com/future-agi/future-agi.git && ls future-agi/bin/install',
          { expect: 'future-agi/bin/install', clone: 'future-agi', source: { file: 'README.md', words: 'git clone https://github.com/future-agi/future-agi.git' } });
      },
    },
    {
      name: 'Install',
      caption: 'One command makes the secrets, pulls the images and starts the stack.',
      expected: 'the installer is done and has made the first account',
      async run(d) {
        await d.terminal('your machine', 'cd future-agi && ./bin/install -y', {
          env: ['FAGI_ADMIN_EMAIL', 'FAGI_ADMIN_NAME', 'FAGI_ADMIN_PASSWORD', 'COMPOSE_PROJECT_NAME', 'DOCKER_HOST'], minutes: 60,
          expect: 'Account created for', source: { file: 'bin/install', words: 'Account created for' } });
      },
    },
    {
      name: 'Sign in',
      caption: 'The first account was made by the installer.',
      expected: 'the app, served from this machine, asks what the person works on',
      async run(d) {
        await d.open(SIGN_IN.route, SIGN_IN.email);
        await d.fill(SIGN_IN.email, d.env('FAGI_ADMIN_EMAIL', 'the first account of the install'));
        await d.offCamera(() => d.fill(SIGN_IN.password, d.env('FAGI_ADMIN_PASSWORD', 'its password')));
        await d.click(SIGN_IN.submit);
        await d.see(ROLE_QUESTION);
      },
    },
    {
      name: 'Set up the workspace',
      caption: 'Two short questions and a name for the organization finish the set-up.',
      expected: 'the app opens in the new workspace',
      async run(d) {
        await setUpWorkspace(d, 'Acme Support');
      },
    },
  ],
});
