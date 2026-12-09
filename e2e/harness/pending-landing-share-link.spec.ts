// The invitation POST may also return an OSS share link. It is a distinct
// capability for the same invitation (accounts/services/invitation_links.py:
// delivery "share"), never a copy of the emailed link (delivery "email").
import { deflateSync } from 'node:zlib';
import { test, expect } from '@playwright/test';
import { assertPublicShareLink } from '../lib/pending-landing-invite';

const origin = 'http://localhost:3100', uid = 'MTExMTExMTEtMTExMS00MTExLTgxMTEtMTExMTExMTExMTEx';
const email = 'e2e-11111111-1111-4111-8111-111111111111-invite@example.invalid';
const base = { invite: 'inv-1', organization: 'org-1', user: 'user-1', email, generation: 'gen-1', activation: true };
// Django signing.dumps(compress=True) shape: '.' + base64url(zlib(json)) + ':' + timestamp + ':' + signature.
const token = (payload: object, sig = 'c2lnbmF0dXJl') =>
  `.${deflateSync(Buffer.from(JSON.stringify(payload))).toString('base64url')}:1tAbCd:${sig}`;
const link = (payload: object, at = origin, id = uid, sig?: string) => `${at}/auth/jwt/invitation/accept/${id}/${token(payload, sig)}`;
const delivered = link({ ...base, delivery: 'email' });
const share = (over: object = {}, at?: string, id?: string) =>
  [{ email, invite_link: link({ ...base, delivery: 'share', ...over }, at, id, 'b3RoZXJzaWc') }];

test('share link: the same invitation as a distinct share capability passes', () => {
  expect(() => assertPublicShareLink(delivered, share(), email)).not.toThrow();
});

test('share link: no public links (non-OSS) is not a share-link check', () => {
  expect(() => assertPublicShareLink(delivered, undefined, email)).not.toThrow();
});

test('share link: a copy of the emailed link is refused', () => {
  expect(() => assertPublicShareLink(delivered, [{ email, invite_link: delivered }], email))
    .toThrow('pending landing invite refused: public link reuses the email capability');
});

for (const [name, links, reason] of [
  ['none for the invitee', [], 'public link count'],
  ['two for the invitee', [...share(), ...share()], 'public link count'],
  ['another origin', share({}, 'http://127.0.0.1:3100'), 'public link shape'],
  ['another uid', share({}, origin, 'MjIy'), 'public link uid'],
  ['an email capability', share({ delivery: 'email' }), 'public link is not a share capability'],
  ['another invitation', share({ invite: 'inv-2' }), 'public link names another invitation'],
  ['another generation', share({ generation: 'gen-2' }), 'public link names another invitation'],
  ['another activation', share({ activation: false }), 'public link names another invitation'],
] as const) {
  test(`share link: ${name} is refused`, () => {
    expect(() => assertPublicShareLink(delivered, links as { email: string; invite_link: string }[], email))
      .toThrow(`pending landing invite refused: ${reason}`);
  });
}

test('share link: an unreadable token is refused', () => {
  const bad = [{ email, invite_link: `${origin}/auth/jwt/invitation/accept/${uid}/.bm90LXpsaWI:1tAbCd:c2ln` }];
  expect(() => assertPublicShareLink(delivered, bad, email)).toThrow('pending landing invite refused: public link payload');
});

test('share link: a delivered link that is not the email capability is refused', () => {
  const sharedOnly = link({ ...base, delivery: 'share' });
  expect(() => assertPublicShareLink(sharedOnly, share(), email))
    .toThrow('pending landing invite refused: delivered link is not the email capability');
});
