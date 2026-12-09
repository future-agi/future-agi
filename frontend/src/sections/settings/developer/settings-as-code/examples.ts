/**
 * Static CLI commands and v1 settings file example for Workspace settings as code.
 * Profiles name workspaces — never simulation environments — and never deploy or train your agent.
 */

export const SETTINGS_FILE_NAME = "futureagi.settings.yaml";

export function formatProfileSlug(workspaceName?: string | null): string {
  const cleaned = (workspaceName || "staging")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return cleaned || "staging";
}

export function buildSettingsCommands(workspaceName?: string | null): string {
  const profile = formatProfileSlug(workspaceName);

  return `# Example CLI workflow (replace <placeholders> with your workspace and plan IDs)
# 1. Preview what would change in ${profile} — nothing is applied
fagi settings plan --profile ${profile} -f ${SETTINGS_FILE_NAME}

# 2. Apply a reviewed plan to ${profile}
fagi settings apply --profile ${profile} --plan <plan-id>

# 3. Promote last-applied settings into ${profile} (matches "Promote from…")
fagi settings promote --from <source-workspace> --to ${profile}

# 4. Roll back an applied plan in ${profile}, where reversible
fagi settings rollback --profile ${profile} --plan <plan-id>`;
}

export const SETTINGS_YAML_SAMPLE = `# ${SETTINGS_FILE_NAME}
version: 1

prompts:
  support-greeting:
    description: First reply on a support chat
    model: gpt-4o-mini
    configuration:
      temperature: 0.2
      max_tokens: 400
    messages:
      - role: system
        content_file: prompts/support-greeting.system.md
      - role: user
        content: "{{question}}"`;
