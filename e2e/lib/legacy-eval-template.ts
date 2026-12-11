import pg from 'pg';
import { E2E } from './env';

// Legacy eval templates predating create-v2's current defaults cannot be seeded
// through the public API alone (.claude/skills/writing-e2e-flows/references/harness-gaps.md:43).
// Keys unconditionally added by create-v2 (futureagi/model_hub/views/separate_evals.py)
// that older persisted templates do not carry.
export const LEGACY_STRIPPED_KEYS = [
  'template_format',
  'error_localizer_enabled',
  'check_internet',
  'pass_threshold',
  'few_shot_examples',
  'choices',
] as const;

/** Strips newer config keys from one freshly-seeded template row and its V1
 * default snapshot via a dedicated connection so StateProbe remains read-only
 * (same scoped PG planting pattern as lib/existing-customer.ts and
 * lib/metric-settle.ts). Fails loudly unless exactly one template row and one
 * V1 default snapshot row are updated and the RETURNING payloads omit every
 * stripped key. */
export async function plantLegacyTemplateShape(
  templateId: string,
  organizationId: string,
): Promise<Record<string, unknown>> {
  let where: string; // host:port only, never credentials
  try {
    where = new URL(E2E.pgUrl).host;
  } catch {
    throw new Error(
      "legacy eval plant: E2E_PG_URL is missing or not a URL (is E2E_PG_URL the stack's database?)",
    );
  }
  const client = new pg.Client({ connectionString: E2E.pgUrl });
  try {
    await client.connect();
    const tplUpdate = await client.query<{ config: Record<string, unknown> }>(
      `UPDATE model_hub_evaltemplate
          SET config = config - $3::text[]
        WHERE id = $1 AND organization_id = $2
        RETURNING config`,
      [templateId, organizationId, [...LEGACY_STRIPPED_KEYS]],
    );
    if (tplUpdate.rowCount !== 1) {
      throw new Error(
        `legacy eval plant: stripping template ${templateId} changed ${tplUpdate.rowCount} rows `
          + `in Postgres at ${where}, expected exactly 1`,
      );
    }
    const plantedConfig = tplUpdate.rows[0]?.config ?? {};
    for (const key of LEGACY_STRIPPED_KEYS) {
      if (key in plantedConfig) {
        throw new Error(
          `legacy eval plant: expected ${key} absent from model_hub_evaltemplate.config after strip`,
        );
      }
    }

    const verUpdate = await client.query<{
      id: string;
      version_number: number;
      config_snapshot: Record<string, unknown>;
    }>(
      `UPDATE model_hub_eval_template_version
          SET config_snapshot = config_snapshot - $3::text[]
        WHERE eval_template_id = $1 AND organization_id = $2 AND is_default = true AND deleted = false
        RETURNING id, version_number, config_snapshot`,
      [templateId, organizationId, [...LEGACY_STRIPPED_KEYS]],
    );
    if (verUpdate.rowCount !== 1) {
      throw new Error(
        `legacy eval plant: stripping V1 snapshot for ${templateId} changed ${verUpdate.rowCount} rows `
          + `in Postgres at ${where}, expected exactly 1`,
      );
    }
    if (verUpdate.rows[0]?.version_number !== 1) {
      throw new Error(
        `legacy eval plant: expected version_number 1 for ${templateId}, got ${verUpdate.rows[0]?.version_number}`,
      );
    }
    const plantedSnapshot = verUpdate.rows[0]?.config_snapshot ?? {};
    for (const key of LEGACY_STRIPPED_KEYS) {
      if (key in plantedSnapshot) {
        throw new Error(
          `legacy eval plant: expected ${key} absent from model_hub_eval_template_version.config_snapshot after strip`,
        );
      }
    }

    return plantedConfig;
  } finally {
    await client.end();
  }
}
