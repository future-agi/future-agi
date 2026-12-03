import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Collapse,
  MenuItem,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  toVersion,
  useAgentDetail,
  useAgentVersion,
  useBuildPreflight,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  createHarnessJob,
  harnessIdempotencyKey,
} from "src/api/harness/harness";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { MAX_SCENARIO_COUNT } from "src/pages/dashboard/harness/requestMapper";
import BuildTestField from "src/sections/simulate/environments/buildDrawer/forms/shared/BuildTestField";
import BuildSourceFields from "src/sections/simulate/environments/buildDrawer/forms/shared/BuildSourceFields";
import useBuildSources from "src/sections/simulate/environments/buildDrawer/forms/shared/useBuildSources";
import ParallelismField from "src/sections/simulate/environments/panels/ParallelismField";
import { clampParallelism } from "src/sections/simulate/environments/parallelism.constants";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import { LabeledField } from "./bits";
import { MONO } from "./format";
import { buildFromAgentPayload, readyToBuild } from "./buildPayload";
import { isHostedPollingSource } from "./autoTracerCatalog";
import AgentTracingProjectNote from "./AgentTracingProjectNote";

const DEFAULT_SCENARIO_COUNT = 10;
const SPENT_KEY_TEXT =
  "This build was already sent with different settings. Press Build environment again to send it as a new build.";
const QUICK_COUNTS = [10, 25, 50, 100].filter((n) => n <= MAX_SCENARIO_COUNT);

const scenarioCountOf = (text) => {
  const count = Number(text);
  return Number.isInteger(count) && count >= 1 && count <= MAX_SCENARIO_COUNT
    ? count
    : null;
};

function Check({ check }) {
  const ok = check.status === "ok";
  return (
    <Stack direction="row" spacing={1} alignItems="flex-start">
      <Iconify
        icon={ok ? "solar:check-circle-linear" : "solar:danger-triangle-linear"}
        width={16}
        sx={{
          color: ok ? "status.success.fg" : "status.warning.fg",
          mt: 0.25,
        }}
      />
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {check.message}
      </Typography>
    </Stack>
  );
}

Check.propTypes = { check: PropTypes.object.isRequired };

/**
 * Build an environment from this agent: pick a checked version (production by
 * default), name it, choose how many scenarios, read the preflight, build.
 * The environment binds to the agent and stays on the version it was built from.
 */
const LOAD_OLDER = "load-older-versions";

export default function BuildEnvironmentDialog({ agent, open, onClose }) {
  const navigate = useNavigate();
  const reduceMotion = usePrefersReducedMotion();
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const needsDetailHydration = Boolean(
    open &&
      agent.id &&
      (agent.observeProject === undefined ||
        (isHostedPollingSource(agent.source, agent.provider) &&
          agent.observabilityEnabled === undefined)),
  );
  const agentDetailQuery = useAgentDetail(agent.id, {
    enabled: needsDetailHydration,
  });
  const [linkedProject, setLinkedProject] = useState(null);
  useEffect(() => {
    setLinkedProject(null);
  }, [agent.id, open]);
  const resolvedAgent = agentDetailQuery.data
    ? { ...agent, ...agentDetailQuery.data }
    : agent;
  const effectiveProject = resolvedAgent.observeProject ?? linkedProject;
  const effectiveAgent = effectiveProject
    ? { ...resolvedAgent, observeProject: effectiveProject }
    : resolvedAgent;
  const waitingForDetail =
    agent.observeProject === undefined && agentDetailQuery.isLoading;
  const projectStateKnown =
    agent.observeProject !== undefined ||
    Boolean(agentDetailQuery.data) ||
    Boolean(linkedProject);
  const lacksTracingProject =
    projectStateKnown && !waitingForDetail && !effectiveProject;
  const list = useAgentDefinitionVersions({ selectedAgentId: agent.id });
  const versions = useMemo(
    () =>
      (list.data?.pages ?? [])
        .flatMap((p) => p.results ?? [])
        .map(toVersion)
        .filter(readyToBuild),
    [list.data],
  );
  const [versionId, setVersionId] = useState(agent.activeVersionId || "");
  const [name, setName] = useState(`${agent.name} environment`);
  const [scenarioText, setScenarioText] = useState(
    String(DEFAULT_SCENARIO_COUNT),
  );
  const scenarioCount = scenarioCountOf(scenarioText);
  const [parallelismInput, setParallelismInput] = useState("1");
  const parallelism = clampParallelism(parallelismInput);
  const sources = useBuildSources();
  const [testFocus, setTestFocus] = useState("");
  const [building, setBuilding] = useState(false);
  const inFlight = useRef(false);
  const buildKey = useRef(null);
  useEffect(() => {
    if (open) buildKey.current = harnessIdempotencyKey();
  }, [open]);
  // The text outlives `errorOpen` so the alert keeps it while it collapses.
  const [error, setError] = useState("");
  const [errorOpen, setErrorOpen] = useState(false);
  const chosen =
    versionId || versions.find((v) => v.isActive)?.id || versions[0]?.id || "";
  // The chosen version may be past the first page of the list: its own read
  // stands in, so an old production version still builds.
  const detail = useAgentVersion(agent.id, chosen);
  const listed = versions.find((v) => v.id === chosen);
  const version =
    listed ||
    (detail.data
      ? {
          id: detail.data.id,
          label: detail.data.label,
          isActive: detail.data.isActive,
          source: detail.data.source,
        }
      : null);
  const options = listed || !version ? versions : [version, ...versions];
  const preflight = useBuildPreflight(agent.id, chosen, { enabled: !!chosen });
  const blocked = !preflight.data?.ok;
  // Nothing stops the build, so the person chooses: the button says so.
  const warned =
    !blocked &&
    preflight.data.checks.some((check) => check.status === "warning");
  const reason = lacksTracingProject
    ? "Link a tracing project first"
    : !name.trim()
      ? "Name it first"
      : !scenarioCount
        ? `Scenarios must be between 1 and ${MAX_SCENARIO_COUNT}`
        : !version
          ? "Pick a version to build from"
          : preflight.isLoading
            ? "Checking the version"
            : preflight.isError
              ? errorMessage(preflight.error)
              : preflight.data && !preflight.data.ok
                ? "Fix what the preflight found first"
                : "";

  const build = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    if (!buildKey.current) buildKey.current = harnessIdempotencyKey();
    setBuilding(true);
    setErrorOpen(false);
    try {
      const dto = await createHarnessJob(
        buildFromAgentPayload({
          agent,
          version,
          name: name.trim(),
          scenarioCount,
          parallelism,
          testFocus,
          sourceSelection: sources.selection,
        }),
        buildKey.current,
      );
      onClose();
      navigate(paths.dashboard.simulate.environments.detail(dto.job.job_id));
    } catch (e) {
      const spent = e?.error === "idempotency_conflict";
      if (spent) buildKey.current = harnessIdempotencyKey();
      setBuilding(false);
      setError(spent ? SPENT_KEY_TEXT : errorMessage(e));
      setErrorOpen(true);
    } finally {
      inFlight.current = false;
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      isLoading={building}
      title="Build environment"
      subTitle={`We read ${agent.name} and build its environment: simulated tools, seeded data, rules and scenarios.`}
      actionBtnTitle={warned ? "Build anyway" : "Build environment"}
      isValid={
        !lacksTracingProject &&
        !waitingForDetail &&
        !!version &&
        !!name.trim() &&
        !!scenarioCount &&
        !blocked &&
        !sources.blocked
      }
      onSubmit={build}
      modalWidth="560px"
      paperSx={{ maxHeight: "calc(100vh - 64px)" }}
      dialogActionSx={{ mt: 0, flexShrink: 0 }}
    >
      <Box sx={{ overflowY: "auto", minHeight: 0, flex: 1, pr: 0.5 }}>
        <Stack spacing={2}>
          {!waitingForDetail && projectStateKnown && (
            <AgentTracingProjectNote
              agent={effectiveAgent}
              canEdit={canEdit}
              showObservabilitySwitch
              onLinked={(proj) => {
                setLinkedProject(proj);
                preflight.refetch?.();
              }}
            />
          )}
          <LabeledField id="build-env-name" label="Name">
            <TextField
              id="build-env-name"
              size="small"
              fullWidth
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ "data-testid": "build-env-name" }}
            />
          </LabeledField>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
            <LabeledField
              id="build-env-version"
              label="Built from version"
              sx={{ flex: 1, minWidth: 0 }}
            >
              <TextField
                id="build-env-version"
                select
                size="small"
                fullWidth
                value={chosen}
                onChange={(e) =>
                  e.target.value === LOAD_OLDER
                    ? list.fetchNextPage()
                    : setVersionId(e.target.value)
                }
                inputProps={{ "data-testid": "build-env-version" }}
              >
                {options.map((v) => (
                  <MenuItem key={v.id} value={v.id} sx={{ fontFamily: MONO }}>
                    {v.label}
                    {v.isActive ? " · in production" : ""}
                  </MenuItem>
                ))}
                {list.hasNextPage && (
                  <MenuItem
                    value={LOAD_OLDER}
                    disabled={list.isFetchingNextPage}
                  >
                    {list.isFetchingNextPage
                      ? "Loading older versions…"
                      : "Load older versions"}
                  </MenuItem>
                )}
              </TextField>
            </LabeledField>
            <LabeledField
              id="build-env-scenarios"
              label="Scenarios to start with"
              error={
                scenarioCount
                  ? undefined
                  : `Between 1 and ${MAX_SCENARIO_COUNT}`
              }
              sx={{ flex: 1, minWidth: 0 }}
            >
              <TextField
                id="build-env-scenarios"
                size="small"
                fullWidth
                type="number"
                value={scenarioText}
                onChange={(e) => setScenarioText(e.target.value)}
                error={!scenarioCount}
                inputProps={{
                  min: 1,
                  max: MAX_SCENARIO_COUNT,
                  step: 1,
                  "data-testid": "build-env-scenarios",
                }}
              />
            </LabeledField>
          </Stack>
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <ToggleButtonGroup
              exclusive
              size="small"
              value={
                QUICK_COUNTS.includes(scenarioCount) ? scenarioCount : null
              }
              onChange={(_, n) => n != null && setScenarioText(String(n))}
              aria-label="Scenarios to start with"
            >
              {QUICK_COUNTS.map((n) => (
                <ToggleButton key={n} value={n}>
                  {n}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              The environment tests this version first. You can add scenarios
              and switch versions afterwards.
            </Typography>
          </Stack>
          <BuildTestField value={testFocus} onChange={setTestFocus} />
          <BuildSourceFields sources={sources} disabled={building} />
          <ParallelismField
            value={parallelism}
            input={parallelismInput}
            onChange={setParallelismInput}
          />
          {preflight.isLoading && (
            <Typography
              sx={{ typography: "s2", color: "text.secondary" }}
              data-testid="build-env-preflight-loading"
            >
              Checking the version…
            </Typography>
          )}
          {preflight.data && (
            <Box data-testid="build-env-preflight">
              <Stack spacing={0.75}>
                {preflight.data.checks.map((check) => (
                  <Check key={check.name} check={check} />
                ))}
              </Stack>
            </Box>
          )}
          {reason && (
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography
                sx={{ typography: "s2", color: "text.secondary" }}
                data-testid="build-env-reason"
              >
                {reason}
              </Typography>
              {preflight.isError && (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => preflight.refetch()}
                >
                  Retry
                </Button>
              )}
            </Stack>
          )}
          <Stack
            direction="row"
            spacing={0.75}
            alignItems="flex-start"
            sx={{
              px: 1.25,
              py: 1,
              borderRadius: 1,
              bgcolor: "background.muted",
            }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              width={14}
              sx={{ color: "text.subtitle", flexShrink: 0, mt: 0.125 }}
            />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              One environment per materially different setup: data or systems,
              channel, market, language or product line. Not one per version.
            </Typography>
          </Stack>
          <Collapse
            in={errorOpen}
            timeout={reduceMotion ? 0 : "auto"}
            unmountOnExit
            // The gap lives inside, so the closed alert adds no Stack gap.
            sx={{ mt: -2 }}
          >
            <Alert severity="error" sx={{ mt: 2 }}>
              {error}
            </Alert>
          </Collapse>
        </Stack>
      </Box>
    </ModalWrapper>
  );
}

BuildEnvironmentDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
};
