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
  const target = profile === "production" ? "production" : "production";
  const source = profile === "production" ? "staging" : profile;

  return `# What would change in the ${profile} workspace — nothing is applied
fagi settings plan --profile ${profile} -f ${SETTINGS_FILE_NAME}

# Apply that reviewed plan
fagi settings apply --profile ${profile} --plan plan-7f3a9c21

# Copy the approved settings from ${source} to ${target}
fagi settings promote --from ${source} --to ${target}

# Undo a change, where it can be undone
fagi settings rollback --profile ${target} --plan plan-7f3a9c21`;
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
