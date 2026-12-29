import { runDocker } from './docker-command';
import { resolveBackendContainer } from './simulate-seed';

/**
 * Puts one account into the state behind the emailed sign-in unlock link, and
 * reads it back, with the platform's own helpers inside the selected stack's
 * backend container.
 *
 * The e2e stack has no mail inbox, so a flow cannot read the delivered email.
 * The seed writes the account-wide block that too many failed sign-ins write,
 * without sending those sign-ins (failures are also counted per address, which
 * every spec shares), and returns the link the email would carry. The backend
 * tests cover the failure limit and the email itself.
 */
const SEED = `
import json, os, time
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.core.cache import cache
from accounts.models import User
from accounts.services.signin_unlock import (
    account_attempt_keys,
    build_signin_unlock_url,
    is_account_signin_blocked,
    issue_signin_unlock_token,
)
args = json.loads(os.environ["SEED_ARGS"])
result = {}
if args.get("blockSeconds"):
    user = User.objects.get(email=args["email"])
    seconds = args["blockSeconds"]
    _, block_key = account_attempt_keys(user.email)
    cache.set(block_key, {"blocked": True, "expiry": time.time() + seconds}, seconds)
    token = issue_signin_unlock_token(user)
    if not token:
        raise SystemExit("no unlock token was issued")
    result["link"] = build_signin_unlock_url(token)
result["blocked"] = is_account_signin_blocked(args["email"])
print("SIGNIN_UNLOCK_SEED " + json.dumps(result))
`;

const RESULT = 'SIGNIN_UNLOCK_SEED ';

function run(args: { email: string; blockSeconds?: number }): { link?: string; blocked: boolean } {
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed sign-in unlock state in ${container}`, ['exec', '-e', `SEED_ARGS=${JSON.stringify(args)}`,
    container, 'sh', '-c', `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED}'`,
  ], { privateDiagnostics: true });
  const line = stdout.split('\n').find((candidate) => candidate.startsWith(RESULT));
  if (!line) throw new Error('sign-in unlock seed printed no result');
  return JSON.parse(line.slice(RESULT.length)) as { link?: string; blocked: boolean };
}

/** Blocks sign-in for the account and returns the link its unlock email would carry. */
export function blockSigninWithUnlockLink(email: string): string {
  const { link, blocked } = run({ email, blockSeconds: 600 });
  if (!link || !blocked) throw new Error('sign-in unlock seed did not block the account');
  return link;
}

/** Whether the account-wide sign-in block is still held. */
export function isSigninBlocked(email: string): boolean {
  return run({ email }).blocked;
}
