import PropTypes from "prop-types";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Stack,
  Switch,
  Tooltip,
  Typography,
  Button,
  TextField,
} from "@mui/material";
import { harnessEnvironmentQuery } from "src/api/simulate-environments/environment";
import {
  useRenameEnvironment,
  useUpdateEnvironmentEgressDomains,
} from "src/api/simulate-environments/environments";
import { useUpdateWorkspaceProductionScenarios } from "src/api/simulate-environments/evidenceSources";
import SectionCard from "../../components/SectionCard";
import CopyField from "../../components/CopyField";
import CopyButton from "src/sections/common/ux/CopyButton";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { validateEnvName, MAX_ENV_NAME } from "../renameEnvironment";
import { envVarGroups } from "./envVarGroups";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

const EGRESS_HOST_LABEL = "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?";
const EGRESS_HOSTNAME_PATTERN = new RegExp(
  `^${EGRESS_HOST_LABEL}(?:\\.${EGRESS_HOST_LABEL})+$`,
);

export function validateEgressDomainsInput(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { ok: true, value: [] };
  }
  const domains = new Set();
  for (const part of raw.split(/[,\n]/)) {
    const cleaned = part.trim().toLowerCase().replace(/\.$/, "");
    if (!cleaned) continue;
    if (cleaned.length > 253 || !EGRESS_HOSTNAME_PATTERN.test(cleaned)) {
      return {
        ok: false,
        error:
          "Enter public hostnames only (e.g. api.example.com), separated by commas.",
      };
    }
    domains.add(cleaned);
  }
  return { ok: true, value: Array.from(domains).sort() };
}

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
  // name without a manual refetch. `nameDraft` is null until the user edits, so
  // the input follows the detail until then (§6 may resolve after first render).
  const currentName = detail?.overview?.name ?? env?.name ?? "";
  const rename = useRenameEnvironment();
  const updateEgress = useUpdateEnvironmentEgressDomains();
  const updateProdScenarios = useUpdateWorkspaceProductionScenarios(env.id);
  const { canEdit, canUnlockVersion: isAdmin } = useSimulationAccess();
  const workspaceId = detail?.settings?.workspace_id ?? null;
  const allowProductionScenarios =
    detail?.settings?.allow_production_scenarios ?? true;
  const [prodError, setProdError] = useState(null);
  const [nameDraft, setNameDraft] = useState(null);
  const [nameError, setNameError] = useState(null);
  const displayName = nameDraft ?? currentName;
  const currentEgressDomains = Array.isArray(
    detail?.settings?.security?.allowed_egress_domains,
  )
    ? detail.settings.security.allowed_egress_domains
    : [];
  const currentEgressText = currentEgressDomains.join(", ");
  const [egressDraft, setEgressDraft] = useState(null);
  const [egressError, setEgressError] = useState(null);
  const displayEgress = egressDraft ?? currentEgressText;
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const canRename = backed && !locked && !benchmarkLocked;
  const nameChanged = displayName.trim() !== currentName;
  const egressChanged = displayEgress.trim() !== currentEgressText.trim();

  const saveEgressDomains = () => {
    const check = validateEgressDomainsInput(displayEgress);
    if (!check.ok) {
      setEgressError(check.error);
      return;
    }
    setEgressError(null);
    updateEgress.mutate(
      { id: env.id, allowedEgressDomains: check.value },
      {
        onSuccess: () => setEgressDraft(null),
        onError: (e) =>
          setEgressError(
            e?.response?.data?.message ||
              e?.response?.data?.detail ||
              e?.message ||
              "Couldn't update egress domains.",
          ),
      },
    );
  };

  const saveName = () => {
    const check = validateEnvName(displayName);
    if (!check.ok) {
      setNameError(check.error);
      return;
    }
    setNameError(null);
    rename.mutate(
      { id: env.id, name: check.value },
      {
        onSuccess: () => setNameDraft(null),
        onError: (e) =>
          setNameError(e?.message || "Couldn't rename the environment."),
      },
    );
  };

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
              <Box>
                <Typography
                  sx={{ typography: "s1", fontWeight: 500, mb: 0.625 }}
                >
                  Environment name
                </Typography>
                {canRename ? (
                  <>
                    <Stack
                      direction={{ xs: "column", sm: "row" }}
                      spacing={1}
                      alignItems={{ sm: "flex-start" }}
                    >
                      <TextField
                        size="small"
                        value={displayName}
                        onChange={(e) => setNameDraft(e.target.value)}
                        error={Boolean(nameError)}
                        helperText={
                          nameError || `1–${MAX_ENV_NAME} characters.`
                        }
                        inputProps={{
                          "aria-label": "Environment name",
                          maxLength: MAX_ENV_NAME + 1,
                          readOnly: !canEdit,
                        }}
                        sx={{ flex: 1, maxWidth: 460 }}
                      />
                      <ViewerLock
                        locked={!canEdit}
                        title={WORKSPACE_COPY.viewer.rename}
                      >
                        <Button
                          variant="outlined"
                          size="small"
                          onClick={saveName}
                          disabled={
                            !canEdit || !nameChanged || rename.isPending
                          }
                          color="inherit"
                          sx={{ mt: { sm: 0.25 } }}
                        >
                          {rename.isPending ? "Renaming…" : "Rename"}
                        </Button>
                      </ViewerLock>
                    </Stack>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                        mt: 0.625,
                      }}
                    >
                      Renaming changes the identifier used by runs and SDK
                      clients.
                    </Typography>
                  </>
                ) : (
                  <>
                    <Typography sx={{ typography: "s1" }}>
                      {currentName || "-"}
                    </Typography>
                    {benchmarkLocked && (
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.subtitle",
                          mt: 0.625,
                        }}
                      >
                        Locked public benchmark releases cannot be renamed.
                      </Typography>
                    )}
                  </>
                )}
              </Box>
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
            <Stack spacing={1} sx={{ p: 1.5 }}>
              {canRename ? (
                <Stack
                  direction={{ xs: "column", sm: "row" }}
                  spacing={1}
                  alignItems={{ sm: "flex-start" }}
                >
                  <TextField
                    size="small"
                    value={displayEgress}
                    onChange={(e) => {
                      setEgressDraft(e.target.value);
                      if (egressError) setEgressError(null);
                    }}
                    placeholder="api.example.com, turn.example.com"
                    error={Boolean(egressError)}
                    helperText={
                      egressError ||
                      "Comma-separated public hostnames (no scheme or path). Applies to future runs."
                    }
                    inputProps={{
                      "aria-label": "Additional egress domains",
                      readOnly: !canEdit,
                      style: { fontFamily: MONO },
                    }}
                    sx={{ flex: 1, maxWidth: 460 }}
                  />
                  <Box sx={{ mt: { sm: 0.25 } }}>
                    <ViewerLock
                      locked={!canEdit}
                      title={WORKSPACE_COPY.viewer.rename}
                    >
                      <Button
                        variant="outlined"
                        size="small"
                        onClick={saveEgressDomains}
                        disabled={
                          !canEdit || !egressChanged || updateEgress.isPending
                        }
                        color="inherit"
                      >
                        {updateEgress.isPending ? "Saving…" : "Save domains"}
                      </Button>
                    </ViewerLock>
                  </Box>
                </Stack>
              ) : (
                <>
                  <Typography
                    sx={{
                      typography: "s1",
                      fontFamily: currentEgressText ? MONO : undefined,
                      color: currentEgressText
                        ? "text.primary"
                        : "text.secondary",
                    }}
                  >
                    {currentEgressText || "None"}
                  </Typography>
                  {benchmarkLocked && (
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                      }}
                    >
                      Locked public benchmark releases cannot change egress
                      domains.
                    </Typography>
                  )}
                </>
              )}
            </Stack>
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
                        setProdError(null);
                        updateProdScenarios.mutate(
                          {
                            workspaceId,
                            allowProductionScenarios: checked,
                          },
                          {
                            onError: (err) =>
                              setProdError(
                                err?.message ||
                                  "Couldn't update workspace setting.",
                              ),
                          },
                        );
                      }}
                    />
                  </span>
                </Tooltip>
              </Stack>
              {prodError ? <Alert severity="error">{prodError}</Alert> : null}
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
              <Stack
                divider={
                  <Box
                    sx={{ borderBottom: "1px solid", borderColor: "divider" }}
                  />
                }
              >
                {groups.credentialFiles.map((f) => (
                  <Stack
                    key={f.environment_name}
                    direction="row"
                    alignItems="center"
                    spacing={1.5}
                    sx={{ px: 1.5, minHeight: 36 }}
                  >
                    <Typography
                      sx={{
                        flex: 1,
                        minWidth: 0,
                        typography: "s1",
                        fontWeight: 500,
                        fontFamily: MONO,
                        overflowWrap: "anywhere",
                      }}
                    >
                      {f.environment_name}
                    </Typography>
                    <KindTag label="File" />
                  </Stack>
                ))}
              </Stack>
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

const MASK = "••••••••••••";

// A neutral tag: 11/500 secondary text on action.selected, radius 4.
function KindTag({ label }) {
  return (
    <Box
      component="span"
      sx={{
        px: 0.75,
        height: 18,
        display: "inline-flex",
        alignItems: "center",
        borderRadius: "4px",
        typography: "s3",
        fontWeight: 500,
        color: "text.secondary",
        bgcolor: "action.selected",
      }}
    >
      {label}
    </Box>
  );
}
KindTag.propTypes = { label: PropTypes.string };

/**
 * Flatten the two variable groups into the single key · value · kind list Vel's
 * design uses. Secrets have no value returned (encrypted, addressed by name), so
 * they render masked; config carries real values. Credential files are NOT env
 * variables — they are mounted files, so they get their own section, not a row
 * here. `kind` fills the chip slot the design has (its mock `usedBy` field is not
 * in the §6 payload, so the honest signal is which group the variable came from).
 */
function envVarRows(groups) {
  return [
    ...groups.secrets.map((name) => ({
      key: name,
      kind: "Secret",
      masked: true,
    })),
    ...Object.entries(groups.config).map(([key, value]) => ({
      key,
      value: configText(value),
      kind: "Config",
      masked: false,
    })),
  ];
}

// A code agent's config holds its declared tools: list them by name, and show any other
// structured value as JSON rather than "[object Object]".
function configText(value) {
  if (Array.isArray(value) && value.every((item) => item?.name)) {
    return value.map((item) => item.name).join(", ");
  }
  if (value !== null && typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/**
 * The §11 environment-variables view (Secrets + Config only). Matches the
 * design's flat list (key · value · kind chip) but read-only: no add row, no
 * delete, and no eye — a secret's value is never returned, so there is nothing
 * a reveal could show.
 */
function EnvVarsBody({ loading, groups }) {
  const rows = envVarRows(groups);
  if (loading) {
    return (
      <Box sx={{ p: 1.5 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Loading…
        </Typography>
      </Box>
    );
  }
  if (!rows.length) {
    return (
      <Box sx={{ p: 1.5 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          No variables were recorded for this environment.
        </Typography>
      </Box>
    );
  }
  return (
    <Stack
      divider={
        <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
      }
    >
      {rows.map((v) => (
        <Stack
          key={`${v.kind}:${v.key}`}
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 1.5, minHeight: 36 }}
        >
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              fontFamily: MONO,
              width: 220,
              flexShrink: 0,
              pr: 1,
              // A long unbroken identifier (GOOGLE_APPLICATION_CREDENTIALS_JSON)
              // has no space to wrap on, so let it break within the column
              // instead of overflowing into the value.
              overflowWrap: "anywhere",
            }}
          >
            {v.key}
          </Typography>
          {v.masked ? (
            <Typography
              noWrap
              sx={{
                flex: 1,
                minWidth: 0,
                typography: "s1",
                fontFamily: MONO,
                color: "text.subtitle",
              }}
            >
              {MASK}
            </Typography>
          ) : (
            <OverflowTooltip title={v.value}>
              <Typography
                noWrap
                sx={{
                  flex: 1,
                  minWidth: 0,
                  typography: "s1",
                  fontFamily: MONO,
                  color: "text.subtitle",
                }}
              >
                {v.value}
              </Typography>
            </OverflowTooltip>
          )}
          {/* Same slot on every row so the kind tags line up; secrets have nothing to copy. */}
          <Box sx={{ width: 28, flexShrink: 0, display: "flex" }}>
            {!v.masked && (
              <CopyButton
                value={v.value}
                tooltip={`Copy ${v.key}`}
                iconSize={14}
              />
            )}
          </Box>
          <KindTag label={v.kind} />
        </Stack>
      ))}
    </Stack>
  );
}
EnvVarsBody.propTypes = {
  loading: PropTypes.bool,
  groups: PropTypes.object,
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
