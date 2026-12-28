import { demoFlow } from '../recorder/define';
import { ROLE_QUESTION, setUpWorkspace, SIGN_IN } from '../recorder/sign-in';
import { app, made } from '../recorder/target';

const REGISTER = 'sections/auth/jwt/jwt-register-view.jsx';
const SENT = 'sections/auth/jwt/PasswordSentView.jsx/PasswordSentLogin.jsx';
const PASSWORD = 'sections/auth/jwt/jwt-password-reset-view.jsx';
const CREDITS = 'sections/settings/BillingV2/gateway-credits/GatewayCreditsSection.jsx';
const KEYS = 'sections/gateway/keys/KeyManagementSection.jsx';
const CREATE = 'sections/gateway/keys/CreateKeyDialog.jsx';
const REVEAL = 'sections/gateway/keys/OneTimeKeyReveal.jsx';
const LOGS = 'sections/gateway/logs/RequestExplorerSection.jsx';
const DETAIL = 'sections/gateway/logs/RequestDetailDrawer.jsx';
const PROVIDER = 'sections/gateway/providers/AddProviderDialog.jsx';

// Signup credits and the Billing page exist on a cloud deployment only, and there the password is set through a link
// that comes by e-mail.
demoFlow({
  id: 'gateway',
  title: 'AI Gateway',
  subtitle: 'From sign-up to the first model call, its cost in the logs, and your own provider key.',
  viewports: ['desktop', 'phone'],
  account: 'none',
  once: ['DEMO_SIGNUP_EMAIL'],
  stack: [
    'a cloud deployment: self-hosted ones have neither signup credits nor a Billing page',
    'no launch waitlist (LAUNCH_WAITLIST_ENABLED): it holds new accounts before the workspace is set up',
    'reCAPTCHA off (RECAPTCHA_ENABLED), or set so that it accepts the browser of the recorder',
    'signup credits switched on, so that a new organization starts with AI Gateway credits above zero',
    'room for two sign-ups per run: SIGNUP_MAX_PER_IP_PER_DAY is 3 and SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY is 5 by default',
  ],
  steps: [
    {
      name: 'Sign up',
      caption: 'A new customer creates an account with a name and a work e-mail address.',
      expected: 'the app has sent a link to set the password',
      async run(d) {
        await d.open('/auth/jwt/register', app.label(REGISTER, 'Full name'));
        await d.fill(app.label(REGISTER, 'Full name'), d.env('DEMO_SIGNUP_NAME', 'name of the new synthetic person'));
        await d.fill(app.label(REGISTER, 'Email address'), d.env('DEMO_SIGNUP_EMAIL', 'an address on the synthetic domain, not used before'));
        await d.click(app.button(REGISTER, 'Create account'));
        await d.see(app.heading(SENT, 'Set your password'));
      },
    },
    {
      name: 'Set the password',
      caption: 'The link in the e-mail opens the page for the password; then the person signs in.',
      expected: 'the app asks what the person works on',
      async run(d) {
        await d.fetch('DEMO_SIGNUP_LINK', d.env('DEMO_SIGNUP_LINK_COMMAND', 'a command that waits for the e-mail to DEMO_SIGNUP_EMAIL and prints it, or its link'),
          { env: ['DEMO_SIGNUP_EMAIL'], match: '(?<=/auth/jwt/verify/)[^\\s"\'<>]+' });
        await d.open(`/auth/jwt/verify/${d.env('DEMO_SIGNUP_LINK', 'kept from the e-mail')}`, app.label(PASSWORD, 'Password'));
        const password = d.env('DEMO_SIGNUP_PASSWORD', 'its password');
        await d.offCamera(async () => {
          await d.fill(app.label(PASSWORD, 'Password'), password);
          await d.fill(app.label(PASSWORD, 'Confirm password'), password);
        });
        await d.click(app.button(PASSWORD, 'Update password'));
        await d.fill(SIGN_IN.email, d.env('DEMO_SIGNUP_EMAIL', 'an address on the synthetic domain, not used before'));
        await d.offCamera(() => d.fill(SIGN_IN.password, password));
        await d.click(SIGN_IN.submit);
        await d.see(ROLE_QUESTION);
      },
    },
    {
      name: 'Set up the workspace',
      caption: 'Two short questions and a name for the organization finish the set-up.',
      expected: 'the app opens in the new workspace',
      async run(d) {
        await setUpWorkspace(d, d.env('DEMO_SIGNUP_ORG', 'name of the new organization'));
      },
    },
    {
      name: 'Signup credits',
      caption: 'Billing shows the credits that come with a new account.',
      expected: 'AI Gateway credits with an available balance above zero',
      async run(d) {
        await d.open('/dashboard/settings/billing', app.region(CREDITS, 'AI Gateway credits'));
        await d.see(app.region(CREDITS, 'AI Gateway credits'), /Available\s*\$(?:[1-9]|0\.0*[1-9])/);
      },
    },
    {
      name: 'Create a key',
      caption: 'Each app gets its own gateway key. The secret is shown once and stays masked here.',
      expected: 'the new key is in the list and active',
      async run(d) {
        const name = `support-app-${d.unique}`;
        await d.open('/dashboard/gateway/keys', app.heading(KEYS, 'Gateway keys'));
        await d.click(app.button(KEYS, 'Create key'));
        await d.fill(app.label(CREATE, 'Name', { starts: true, within: app.dialog(CREATE, 'Create API key') }), name);
        await d.click(app.button(CREATE, 'Create key', { within: app.dialog(CREATE, 'Create API key') }));
        await d.see(app.heading(REVEAL, 'Copy your new key'));
        await d.keep('DEMO_GATEWAY_KEY', app.button(REVEAL, 'Copy key'));
        await d.click(app.button(REVEAL, 'Done'));
        await d.see(made(name));
      },
    },
    {
      name: 'Pick a model',
      caption: 'The catalog lists the models that this workspace can call today.',
      expected: 'the chosen model with its provider',
      async run(d) {
        await d.open('/dashboard/gateway/models', app.placeholder('sections/gateway/models/catalog/ModelCatalogPage.jsx', 'Search models'));
        const model = d.env('DEMO_MODEL', 'the model to call, as the catalog names it');
        await d.fill(app.placeholder('sections/gateway/models/catalog/ModelCatalogPage.jsx', 'Search models'), model);
        await d.see(made(d.env('DEMO_MODEL_NAME', 'the title of that model on the page')));
      },
    },
    {
      name: 'Call the model',
      caption: 'One request to the OpenAI-compatible endpoint with the new key.',
      expected: 'the answer of the model',
      only: 'desktop',
      async run(d) {
        await d.terminal('support-app', [
          'curl -sS "$DEMO_GATEWAY_URL/v1/chat/completions" -H "Authorization: Bearer $DEMO_GATEWAY_KEY" \\',
          '  -H "Content-Type: application/json" \\',
          `  -d '{"model":"'"$DEMO_MODEL"'","messages":[{"role":"user","content":"Say hello to Acme Support."}]}'`,
        ].join('\n'), { env: ['DEMO_GATEWAY_URL', 'DEMO_GATEWAY_KEY', 'DEMO_MODEL'], expect: '"choices"' });
      },
    },
    {
      name: 'Request and cost in the logs',
      caption: 'The request is in the logs with its tokens, its duration and what it cost.',
      expected: 'one request to the chosen model, with a cost',
      only: 'desktop',
      async run(d) {
        const model = d.env('DEMO_MODEL', 'the model to call, as the catalog names it');
        await d.open('/dashboard/gateway/logs', app.heading(LOGS, 'Request logs'));
        await d.wait('the request to arrive', made(d.env('DEMO_MODEL_NAME', 'the title of that model on the page')));
        await d.click(made(d.env('DEMO_MODEL_NAME', 'the title of that model on the page')));
        await d.see(app.label(DETAIL, 'Summary'), /\$/);
        await d.click(app.tab(DETAIL, 'Request'));
        await d.see(app.label(DETAIL, 'Request body'), model);
      },
    },
    {
      name: 'Add your own provider key',
      caption: 'A provider account of your own works beside the credits. Its key is never shown again.',
      expected: 'the provider is in the list of this workspace',
      async run(d) {
        await d.open('/dashboard/gateway/providers', app.heading('sections/gateway/providers/ProviderManagementSection.jsx', 'Providers'));
        await d.click(app.button('sections/gateway/providers/ProviderManagementSection.jsx', 'Add provider key'));
        await d.choose(app.label(PROVIDER, 'Provider', { starts: true }), app.option('sections/gateway/providers/byok-presets.js', 'OpenAI', { starts: true }));
        await d.offCamera(() => d.fill(app.label(PROVIDER, 'API key', { starts: true }), d.env('DEMO_PROVIDER_KEY', 'a provider key made for the recording')));
        await d.fill(app.label(PROVIDER, 'Model ID'), d.env('DEMO_PROVIDER_MODEL', 'a model that this key can call'));
        await d.press('Enter');
        await d.wait('the provider to accept the key', app.button(PROVIDER, 'Add provider'), { enabled: true });
        await d.click(app.button(PROVIDER, 'Add provider'));
        await d.see(app.button('sections/gateway/providers/ProviderList.jsx', 'Test provider openai', { source: 'aria-label={`Test provider ${data.name}`}' }));
      },
    },
  ],
});
