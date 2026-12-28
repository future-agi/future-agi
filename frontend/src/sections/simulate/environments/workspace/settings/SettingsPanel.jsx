import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Alert, Box, Stack, Switch, Tooltip, Typography } from "@mui/material";
import { harnessEnvironmentQuery } from "src/api/simulate-environments/environment";
import { useUpdateWorkspaceProductionScenarios } from "src/api/simulate-environments/evidenceSources";
import SectionCard from "../../components/SectionCard";
import CopyField from "../../components/CopyField";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import EgressDomainsField from "./EgressDomainsField";
import EnvironmentNameField from "./EnvironmentNameField";
import { CredentialFilesBody, EnvVarsBody } from "./EnvVariables";
import { envVarGroups } from "./envVarGroups";

/**
 * Environment settings.
 *
 * On a built (backend-backed) environment the contract makes this tab almost
 * entirely read-only: §6 `settings` records how the environment was built, and
 * the name is the only editable field (§8). So this shows two things — the
 * rename field and a read-only view of the environment variables (§11) — both
 * read straight from §6 via the same cache the Evals tab uses (the flagged
 * `useEnvironment` detail merge stays dormant until HARNESS_DETAIL_ENABLED
 * flips, so reading the query here is what makes the tab work today).
 *
 * Run defaults, Build arguments and Versions used to live here too, but had no
 * backend field behind them — they were sample UI. They are preserved,
 * commented, at the foot of this file so they can be revived field by field if
 * the contract ever grows them.
 */
export default function SettingsPanel({ env, backed = false, locked = false }) {
  // §6 detail is the source of truth for a backed env's settings. Shares the
  // ["harness-environment", id] cache the Evals tab already populates.
  const detailQuery = useQuery(
    harnessEnvironmentQuery(env.id, { enabled: backed }),
  );
  const detail = detailQuery.data;
  const groups = envVarGroups(detail?.settings?.agent);

  // §8 rename. Baseline is the §6 name — after a successful PATCH the mutation
  // writes the fresh detail back into this cache, so the field reflects the new
  // name without a manual refetch.
  const currentName = detail?.overview?.name ?? env?.name ?? "";
  const domains = detail?.settings?.security?.allowed_egress_domains;
  const updateProdScenarios = useUpdateWorkspaceProductionScenarios(env.id);
  const { canEdit, canUnlockVersion: isAdmin } = useSimulationAccess();
  const workspaceId = detail?.settings?.workspace_id ?? null;
  const allowProductionScenarios =
    detail?.settings?.allow_production_scenarios ?? true;
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const canRename = backed && !locked && !benchmarkLocked;

  return (
    <Box sx={{ p: 2 }}>
      {!backed ? (
        // The drawer header already says Settings, so no card title here.
        <SectionCard>
          <Box sx={{ p: 1.5 }}>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              Settings appear once this environment has been built.
            </Typography>
          </Box>
        </SectionCard>
      ) : (
        <Stack spacing={2}>
          {/* Environment info — mirrors Vel's design: rename (the one editable
              field, §8) plus the read-only Environment ID. */}
          <SectionCard
            title="Environment info"
            subtitle="Basic details for this environment"
          >
            <Stack spacing={2} sx={{ p: 1.5 }}>
              <EnvironmentNameField
                envId={env.id}
                currentName={currentName}
                canRename={canRename}
                canEdit={canEdit}
                benchmarkLocked={benchmarkLocked}
              />
              <Box sx={{ maxWidth: 460 }}>
                <Typography
                  sx={{ typography: "s3", color: "text.subtitle", mb: 0.5 }}
                >
                  Environment ID
                </Typography>
                <CopyField value={env.id} />
              </Box>
            </Stack>
          </SectionCard>

          <SectionCard
            title="Additional egress domains"
            subtitle="Public hostnames the agent can reach during runs. Everything else is firewalled."
          >
            <EgressDomainsField
              envId={env.id}
              currentDomains={Array.isArray(domains) ? domains : []}
              canChange={canRename}
              canEdit={canEdit}
              benchmarkLocked={benchmarkLocked}
            />
          </SectionCard>

          <SectionCard
            title="Scenarios from production"
            subtitle="Workspace policy for turning production traffic and Error Feed issues into scenarios"
          >
            <Stack spacing={1} sx={{ p: 1.5 }}>
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                spacing={2}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                    Allow scenarios from production
                  </Typography>
                  <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                    When turned off, teams cannot create scenarios from Observe
                    traffic, Error Feed issues, or production-flagged uploads in
                    this workspace. Scenarios already added stay in the suite.
                    Failing cases, datasets, and synthetic transcripts stay
                    available.
                  </Typography>
                </Box>
                <Tooltip
                  title={
                    !isAdmin
                      ? "Only workspace admins can change this setting."
                      : ""
                  }
                >
                  <span>
                    <Switch
                      checked={allowProductionScenarios}
                      disabled={
                        !isAdmin ||
                        !workspaceId ||
                        updateProdScenarios.isPending
                      }
                      inputProps={{
                        "aria-label": "Allow scenarios from production",
                      }}
                      onChange={(_, checked) => {
                        if (!workspaceId) return;
                        updateProdScenarios.mutate({
                          workspaceId,
                          allowProductionScenarios: checked,
                        });
                      }}
                    />
                  </span>
                </Tooltip>
              </Stack>
              {updateProdScenarios.error ? (
                <Alert severity="error">
                  {updateProdScenarios.error.message ||
                    "Couldn't update workspace setting."}
                </Alert>
              ) : null}
            </Stack>
          </SectionCard>

          <SectionCard
            title="Environment variables"
            subtitle="Set when the environment was built. Read-only. Secret values are never shown."
          >
            <EnvVarsBody loading={detailQuery.isLoading} groups={groups} />
          </SectionCard>

          {/* Credential files are mounted files, not env variables — a separate
              section (§11). Shown only when the environment has any. */}
          {groups.credentialFiles.length > 0 && (
            <SectionCard
              title="Credential files"
              subtitle="Mounted into the environment by name. Contents and the original filename are not stored."
            >
              <CredentialFilesBody files={groups.credentialFiles} />
            </SectionCard>
          )}

          {/*
            Run defaults, Build arguments and Versions were here. They are sample
            UI — §6 `settings` is read-only and carries no run-default, build-arg
            or version data — so they are preserved commented at the foot of this
            file rather than shown as if they worked.
          */}
        </Stack>
      )}
    </Box>
  );
}

SettingsPanel.propTypes = {
  env: PropTypes.object.isRequired,
  backed: PropTypes.bool,
  locked: PropTypes.bool,
};

/*
  ────────────────────────────────────────────────────────────────────────────
  SAMPLE SECTIONS — preserved, not shown.

  Run defaults, Build arguments and Versions had no backend behind them: §6
  `settings` is read-only and carries no run-default, build-arg or version data.
  Reviving any of them means adding the field to the contract first, then
  restoring the matching block below plus the props/state/imports it needs
  (`envState`, `patch`; the version/restore state + handlers; `useState`,
  `alpha`, `Slider`, `Switch`, `IconButton`, `Tooltip`, `MenuItem`, `Iconify`,
  `ConfirmDialog`, `MockBadge`, and the since-deleted `envConfig` / `versions`
  fixtures). Full original wiring is in git history.

  --- Run defaults (fixture: DEFAULT_RUNTIME / ISOLATION_OPTIONS, REGION_OPTIONS)
  <SectionCard title="Run defaults"
    subtitle="Every run inherits these unless it overrides them" action={<MockBadge />}>
    ... isolation picker, concurrency / task-timeout / step-budget / retries
    sliders, region select, file-tracking + record-video toggles ...
  </SectionCard>

  --- Build arguments (fixture: DEFAULT_BUILD_ARGS)
  <SectionCard title="Build arguments"
    subtitle="Passed at image build time, not at runtime. One per line: KEY=value"
    action={<MockBadge />}>
    ... multiline KEY=value TextField ...
  </SectionCard>

  --- Versions (fixture: environmentVersions / nextEnvVersion)
  <SectionCard title="Versions"
    subtitle="Every run pins a version, so a result can always be traced to the
    world that produced it" action={<New version button>}>
    ... "What changed in the world?" change-kind picker (ENV_CHANGES) that mints
    v(N+1) via patch(); per-version rows with Switch / Restore; ConfirmDialog
    restore-preflight that forks the environment ...
  </SectionCard>
  ────────────────────────────────────────────────────────────────────────────
*/
