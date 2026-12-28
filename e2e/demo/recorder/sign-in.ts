import type { Driver } from './flow';
import { app } from './target';

const LOGIN = 'sections/auth/jwt/jwt-login-view.jsx';
const CHOICES = 'sections/auth/jwt/constants.js';
const PROFILE = 'sections/auth/jwt/onboarding-profile-form.jsx';
const ORGANIZATION = 'sections/auth/jwt/setup-org.jsx';

/** The sign-in before the first frame of every flow with an account. */
export const SIGN_IN = {
  route: '/auth/jwt/login',
  email: app.label(LOGIN, 'Email address'),
  password: app.label(LOGIN, 'Password'),
  submit: app.button(LOGIN, 'Log in'),
};

/** What a new person sees right after the first sign-in. */
export const ROLE_QUESTION = app.text(CHOICES, 'Backend / Platform Engineer / DevOps');
const MENU = {
  desktop: app.button('sections/omega/shell/NavBrandRow.jsx', 'Collapse sidebar'),
  phone: app.button('sections/omega/shell/OmegaMobileBar.jsx', 'Open navigation'),
};

/** Two questions and the name of the organization, once per new account. */
export async function setUpWorkspace(d: Driver, organization: string) {
  await d.click(ROLE_QUESTION);
  await d.click(app.button(PROFILE, 'Continue'));
  await d.click(app.text(CHOICES, 'Monitor LLMs and Agents'));
  await d.click(app.button(PROFILE, 'Continue'));
  await d.fill(app.label(ORGANIZATION, 'Organization name', { starts: true }), organization);
  await d.click(app.button(ORGANIZATION, 'Continue'));
  await d.wait('the new workspace', MENU[d.viewport]);
}
