import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

// Billing-ledger seeding through the backend container, with the product's own services
// (e2e/lib/ledger_credential_seed.py). There is no public API that mints a ledger service credential
// or grants credit to an org in the test image, so this follows the simulate seeds' pattern.

export interface LedgerCredentialSeed { credential_id: string; token: string }
export interface CreditGrantSeed { entry_id: string; created: boolean }

function runLedgerSeed(env: Record<string, string>): unknown {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-ledger-'));
  const name = `ledger-seed-${suffix}.py`;
  const scriptPath = join(dir, name);
  writeFileSync(scriptPath, readFileSync(fileURLToPath(new URL('./ledger_credential_seed.py', import.meta.url))));
  try {
    return runSeedScript(container, scriptPath, name, { SEED_SUFFIX: suffix, ...env });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/** A ledger service credential bound to every workspace of the organization; its token is returned once. */
export function seedLedgerCredential(organizationId: string): LedgerCredentialSeed {
  return runLedgerSeed({ SEED_ACTION: 'credential', SEED_ORG_ID: organizationId }) as LedgerCredentialSeed;
}

/** Staff-authorized promotional credit for the organization, in micro-dollars. */
export function seedCreditGrant(organizationId: string, micros: number): CreditGrantSeed {
  return runLedgerSeed({ SEED_ACTION: 'grant', SEED_ORG_ID: organizationId,
    SEED_GRANT_MICROS: String(micros) }) as CreditGrantSeed;
}
