import pg from 'pg';
import { E2E } from './env';

// The state model_hub/services/provider_key_auth.py record_auth_failure
// leaves on a saved key the provider rejected once: the time, the provider's
// error class (truncated to ERROR_CLASS_MAX_LENGTH), and a failure count of 1,
// below SHORT_CIRCUIT_THRESHOLD (3), so later calls still reach the provider.
// auth_failure_notified_at is left alone: no admin email was sent.
export const REJECTED_ERROR_CLASS = 'AuthenticationError';

/** Marks ONE org's saved key for one provider as rejected by the provider,
 * through its own connection; the StateProbe stays read-only. The mock stack
 * accepts the saved key, so a flow cannot make the provider reject it.
 * Returns the stored auth_failed_at. Fails unless exactly one live row
 * changed and the values the UPDATE returns match, so a wrong org, a missing
 * key or a wrong E2E_PG_URL (attach mode) is loud. */
export async function markProviderKeyRejected(organizationId: string, provider: string): Promise<Date> {
  let where: string; // host:port only, never the credentials
  try {
    where = new URL(E2E.pgUrl).host;
  } catch {
    throw new Error('provider key rejection: E2E_PG_URL is missing or not a URL (is E2E_PG_URL the stack\'s database?)');
  }
  const client = new pg.Client({ connectionString: E2E.pgUrl });
  try {
    await client.connect();
    // One transaction: a row count other than 1 rolls back, so a failed guard
    // leaves no row changed. Closing the client without COMMIT also discards it.
    await client.query('BEGIN');
    const updated = await client.query<{ auth_failed_at: Date; auth_error_class: string; auth_failure_count: number }>(
      'UPDATE model_hub_apikey SET auth_failed_at = now(), auth_error_class = $3, auth_failure_count = 1 '
      + 'WHERE organization_id = $1 AND provider = $2 AND deleted = false '
      + 'RETURNING auth_failed_at, auth_error_class, auth_failure_count',
      [organizationId, provider, REJECTED_ERROR_CLASS]);
    if (updated.rowCount !== 1) {
      await client.query('ROLLBACK');
      throw new Error(`provider key rejection: org ${organizationId} ${provider} changed ${updated.rowCount} key rows `
        + `in Postgres at ${where}, expected exactly 1 (is the key saved, and is E2E_PG_URL the stack's database?)`);
    }
    const stored = updated.rows[0];
    if (!(stored.auth_failed_at instanceof Date) || stored.auth_error_class !== REJECTED_ERROR_CLASS
      || stored.auth_failure_count !== 1) {
      await client.query('ROLLBACK');
      throw new Error(`provider key rejection: org ${organizationId} ${provider} returned `
        + `auth_failed_at ${String(stored.auth_failed_at)}, error class ${stored.auth_error_class}, `
        + `count ${stored.auth_failure_count}; expected a time, ${REJECTED_ERROR_CLASS} and 1`);
    }
    await client.query('COMMIT');
    return stored.auth_failed_at;
  } finally {
    await client.end();
  }
}
