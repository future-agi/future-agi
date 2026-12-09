// An owner readback is bracketed by token digests to prove the owner's GET touched only the
// issuer's own token. The invitee's live browser session (accepted by the UI before the readback)
// legitimately touches its own tokens meanwhile, so the bracket covers every token EXCEPT the
// invitee's. Cleanup names which protected category differs, by fixed literal, never by value.
import { readFileSync } from 'node:fs';
import { test, expect } from '@playwright/test';

const fixture = readFileSync(new URL('../lib/landing_fixture.py', import.meta.url), 'utf8');
const section = (from: string, to: string) => {
  const start = fixture.indexOf(from);
  expect(start).toBeGreaterThan(-1);
  return fixture.slice(start, fixture.indexOf(to, start));
};

test('owner readback token bracket leaves out the invitee own tokens, begin and seal alike', () => {
  const begin = section("if action == 'begin-owner-readback':", 'receipt = json.loads(args');
  const seal = section("receipt = json.loads(args['readback'])", "if action in ('expire-invite'");
  expect(begin).toContain("'otherTokens'");
  expect(begin).toContain('exclude(pk=user.pk)');
  expect(seal).toContain("receipt['otherTokens']");
  expect(seal).toContain('exclude(pk=user.pk)');
  expect(seal).not.toContain("receipt['categories']['tokens']");
});

test('cleanup names the changed protected category with a fixed literal each', () => {
  const dispose = section("if action == 'dispose-invite':", "require(user is not None");
  for (const name of ['organizations', 'audit', 'users', 'workspaces', 'memberships', 'orgMemberships', 'invites', 'invitedOrgs', 'tokens', 'keys']) {
    expect(dispose).toContain(`current['${name}'] == expected['${name}'], 'preexisting ${name} rows changed'`);
  }
});

test('cleanup removes the audit rows of an invitation whose row a control already deleted', () => {
  const dispose = section("if action == 'dispose-invite':", "require(user is not None");
  expect(dispose).toContain("read_invitation_token(args['token']");
  expect(dispose).toContain('target_id__in=invite_pks');
  const source = readFileSync(new URL('../lib/pending-landing-invite.ts', import.meta.url), 'utf8');
  expect(source).toContain("action: 'dispose-invite', token, undo");
});
