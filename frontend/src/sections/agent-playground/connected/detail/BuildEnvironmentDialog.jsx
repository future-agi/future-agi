import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import { LoadingButton } from "@mui/lab";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  Link,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  agentDetailQueryKey,
  pollWhileChecking,
  toVersion,
  useAgentDetail,
  useAgentVersion,
  useAgentVersionValues,
  useBuildPreflight,
  useRetryVersion,
} from "src/api/agents/agentDetail";
import { useFoundCheck } from "src/api/agents/agentConnect";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  createHarnessJob,
  harnessIdempotencyKey,
} from "src/api/harness/harness";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { MAX_SCENARIO_COUNT } from "src/pages/dashboard/harness/requestMapper";
import BuildTestField from "src/sections/simulate/environments/buildDrawer/forms/shared/BuildTestField";
import BuildSourceFields from "src/sections/simulate/environments/buildDrawer/forms/shared/BuildSourceFields";
import useBuildSources from "src/sections/simulate/environments/buildDrawer/forms/shared/useBuildSources";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import { valuesToUpdate } from "src/sections/simulate/environments/buildDrawer/forms/refusedValues";
import { takeReturnToTopic } from "src/sections/simulate/environments/workspace/returnToTopic";
import { AGENT_PROMPT_MAX_CHARS } from "src/sections/agents/constants";
import { LabeledField } from "./bits";
import { MONO } from "./format";
import { buildFromAgentPayload, readyToBuild } from "./buildPayload";
import { isHostedPollingSource } from "./autoTracerCatalog";
import AgentTracingProjectNote from "./AgentTracingProjectNote";
import AgentKeysForm from "./AgentKeysForm";
import { NewVersionButton } from "./AgentDetailHeader";
import { agentDetailPath } from "./agentDetailTabs";
import { newVersionAction } from "./newVersionAction";
import {
  EDIT_FIXES,
  FIX,
  FIX_LABEL,
  checkFix,
  sentence,
} from "./preflightFixes";
import { CONNECTED_AGENTS_PATH } from "../../agentsTabs";
import {
  missingChoiceText,
  normaliseChoices,
} from "src/sections/agent-playground/connect/envChoices";

const DEFAULT_SCENARIO_COUNT = 10;
const DEFAULT_PARALLELISM = 1;
const SPENT_KEY_TEXT =
  "This build was already sent with different settings. Press Build environment again to send it as a new build.";
const LOAD_OLDER = "load-older-versions";
// Preflight checks of a version that lacks what a LiveKit or phone agent needs,
// and what the Build button says about each.
const VERSION_MISSING_CHECKS = {
  agent_prompt_missing: "Pick a version that has a prompt",
  agent_prompt_too_long: `Pick a version whose prompt is within ${AGENT_PROMPT_MAX_CHARS.toLocaleString("en-US")} characters`,
  livekit_agent_name_missing: "Pick a version that has a dispatch agent name",
};
const versionMissingCheck = (check) =>
  Object.keys(VERSION_MISSING_CHECKS).includes(check.name);

const refusedKeysOf = (e) => {
  const body = e?.response?.data || e;
  const report = body?.preflight_report;
  const refused = report?.rejected ?? report?.invalid;
  return body?.error === "agent_preflight_failed" && Array.isArray(refused)
    ? refused.map(String)
    : [];
};

const scenarioCountOf = (text) => {
  const count = Number(text);
  return Number.isInteger(count) && count >= 1 && count <= MAX_SCENARIO_COUNT
    ? count
    : null;
};

const readingNote = (v) =>
  v.checkStep === "reading" ? "being read" : "being checked";

const isPendingStatus = (status) =>
  status === "pending" || status === "in_progress";

const checkToneOf = (status) => {
  if (status === "ok") {
    return { label: "Verified", color: "status.success.fg" };
  }
  if (status === "warning") {
    return { label: "Warning", color: "status.warning.fg" };
  }
  if (status === "in_progress") {
    return { label: "In progress", color: "status.info.fg" };
  }
  if (status === "pending") {
    return { label: "Pending", color: "status.neutral.fg" };
  }
  return { label: "Failed", color: "status.danger.fg" };
};

function PreflightCard({
  preflight,
  warned,
  isRefreshing,
  onRerun,
  fixOf,
  confirmReady,
}) {
  if (preflight.isLoading) {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        data-testid="build-env-preflight-loading"
        sx={{
          px: 1.5,
          py: 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <CircularProgress size={16} />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Checking the source and credentials…
        </Typography>
      </Stack>
    );
  }

  if (preflight.isError) {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        data-testid="build-env-preflight-error"
        sx={{
          px: 1.5,
          py: 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Iconify
          icon="solar:danger-triangle-bold"
          width={14}
          sx={{ color: "status.danger.fg", flexShrink: 0 }}
        />
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {errorMessage(preflight.error)}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => preflight.refetch?.()}
          sx={{ flexShrink: 0 }}
        >
          Retry
        </Button>
      </Stack>
    );
  }

  if (!preflight.data) return null;

  // What a version lacks is said once, in the warning above this card.
  const checks = (preflight.data.checks ?? []).filter(
    (check) => !versionMissingCheck(check),
  );
  const hasValuesWarning = checks.some(
    (c) => c.name === "values" && c.status === "warning",
  );
  const visibleChecks = hasValuesWarning
    ? checks.filter(
        (c) =>
          !(
            c.name === "credentials" &&
            c.status === "ok" &&
            String(c.message || "").startsWith("0 credential names")
          ),
      )
    : checks;
  const ok = Boolean(preflight.data.ok);
  const failedCount = visibleChecks.filter(
    (c) =>
      c.status !== "ok" && c.status !== "warning" && !isPendingStatus(c.status),
  ).length;
  const inProgressCount = visibleChecks.filter(
    (c) => c.status === "in_progress",
  ).length;
  const pendingCount = visibleChecks.filter((c) =>
    isPendingStatus(c.status),
  ).length;
  const onlyPending = !ok && failedCount === 0 && pendingCount > 0;
  const needsConfirmation =
    onlyPending &&
    inProgressCount === 0 &&
    confirmReady &&
    visibleChecks.every(
      (c) => !isPendingStatus(c.status) || c.name === "found_check",
    );
  const checkNoun = `check${visibleChecks.length === 1 ? "" : "s"}`;
  const headerIcon =
    ok && !warned
      ? "solar:check-circle-bold"
      : onlyPending
        ? "solar:clock-circle-linear"
        : "solar:danger-triangle-bold";
  const headerColor = !ok
    ? onlyPending
      ? inProgressCount > 0
        ? "status.info.fg"
        : "status.neutral.fg"
      : "status.danger.fg"
    : warned
      ? "status.warning.fg"
      : "status.success.fg";
  const headerText = !ok
    ? failedCount > 0
      ? `Needs attention: ${failedCount} of ${visibleChecks.length} ${checkNoun} failed`
      : inProgressCount > 0
        ? `Checks in progress: ${pendingCount} of ${visibleChecks.length} ${checkNoun} pending`
        : needsConfirmation
          ? "Needs your confirmation"
          : pendingCount > 0
            ? `Pending: ${pendingCount} of ${visibleChecks.length} ${checkNoun} pending`
            : "Needs attention"
    : warned
      ? "Ready with warnings"
      : "Ready to build";

  return (
    <Box
      data-testid="build-env-preflight"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 1.5,
          py: 1,
        }}
      >
        {onlyPending && inProgressCount > 0 ? (
          <CircularProgress
            size={14}
            thickness={5}
            sx={{ color: headerColor, flexShrink: 0 }}
          />
        ) : (
          <Iconify
            icon={headerIcon}
            width={14}
            sx={{ color: headerColor, flexShrink: 0 }}
          />
        )}
        <Typography
          sx={{ typography: "s2", fontWeight: 600, flex: 1, minWidth: 0 }}
        >
          {headerText}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={Boolean(isRefreshing ?? preflight.isFetching)}
          onClick={() => (onRerun ? onRerun() : preflight.refetch?.())}
          startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
          sx={{ flexShrink: 0 }}
        >
          Re-run
        </Button>
      </Stack>
      {visibleChecks.map((check) => {
        const tone = checkToneOf(check.status);
        const fix = fixOf ? fixOf(check) : { text: check.message };
        return (
          <Stack
            key={check.name}
            direction="row"
            alignItems="flex-start"
            spacing={1.5}
            sx={{
              px: 1.5,
              py: 0.875,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  overflowWrap: "anywhere",
                }}
              >
                {fix.text}
              </Typography>
              {fix.action && <Box sx={{ mt: 0.75 }}>{fix.action}</Box>}
            </Box>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: tone.color,
                flexShrink: 0,
                pt: 0.125,
              }}
            >
              {tone.label}
            </Typography>
          </Stack>
        );
      })}
    </Box>
  );
}

PreflightCard.propTypes = {
  preflight: PropTypes.object.isRequired,
  warned: PropTypes.bool.isRequired,
  isRefreshing: PropTypes.bool,
  onRerun: PropTypes.func,
  fixOf: PropTypes.func,
  confirmReady: PropTypes.bool,
};

// Append "environment" unless the base name already ends with that word.
export function defaultEnvironmentName(agentName) {
  const base = String(agentName ?? "").trim();
  if (!base) return "Environment";
  return /(?:^|[\s_-])environment$/i.test(base) ? base : `${base} environment`;
}

/**
 * Build an environment from this agent: name it, describe what it should test,
 * pick a checked version and starting scenario count, attach files or a
 * Knowledge Base, review preflight, and build. A page that opens it for a
 * purpose fills in what to test (`initialTestFocus`) and is told the
 * environment's id once its build starts (`onBuilding`).
 */
export default function BuildEnvironmentDialog({
  agent,
  open,
  onClose,
  initialTestFocus = "",
  onBuilding,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const reduceMotion = usePrefersReducedMotion();
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const needsDetailHydration = Boolean(
    open &&
      agent.id &&
      (agent.observeProject === undefined ||
        agent.source === undefined ||
        agent.versionCount === undefined ||
        agent.managedByEnvironment === undefined ||
        (agent.managedByEnvironment === true &&
          agent.managedBy === undefined) ||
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
  const isPhone = resolvedAgent.source === "phone";
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: Boolean(open && agent.id),
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
      (!event.agent_definition_id ||
        event.agent_definition_id === String(agent.id)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: ["agent-definition-versions", agent.id],
      });
    },
  });
  // Polls while a version is checked, so one that passes becomes pickable.
  const list = useAgentDefinitionVersions({
    selectedAgentId: agent.id,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    // A version another page read as being checked may have passed since: the
    // event that said so reached nobody here, and no other one comes.
    refetchOnMount: (queryState) =>
      pollWhileChecking(queryState) ? "always" : true,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const baseMs = pollWhileChecking(queryState);
      // With the socket up too: when another environment ends its reading of a
      // version, the update names that environment, not this agent.
      if (connected && baseMs !== false) return baseMs;
      return fallbackRefetchInterval(queryState, {
        active: baseMs !== false,
        baseMs: baseMs || MIN_FALLBACK_POLL_MS,
      });
    },
  });
  const allVersions = useMemo(
    () =>
      (list.data?.pages ?? []).flatMap((p) => p.results ?? []).map(toVersion),
    [list.data],
  );
  const versions = useMemo(
    () => allVersions.filter(readyToBuild),
    [allVersions],
  );
  const pendingVersions = useMemo(
    () => allVersions.filter((v) => v.check === "pending"),
    [allVersions],
  );
  const newestPending = useMemo(() => {
    if (versions.length > 0) return null;
    const newest = allVersions.find((v) => v.check !== "discarded") ?? null;
    return newest?.check === "pending" ? newest : null;
  }, [allVersions, versions.length]);
  const [versionId, setVersionId] = useState(agent.activeVersionId || "");
  const [name, setName] = useState(() => defaultEnvironmentName(agent.name));
  const [scenarioText, setScenarioText] = useState(
    String(DEFAULT_SCENARIO_COUNT),
  );
  const scenarioCount = scenarioCountOf(scenarioText);
  const sources = useBuildSources();
  const [testFocus, setTestFocus] = useState(initialTestFocus);
  const [building, setBuilding] = useState(false);
  const inFlight = useRef(false);
  const buildKey = useRef(null);
  useEffect(() => {
    if (open) buildKey.current = harnessIdempotencyKey();
  }, [open]);
  // The text outlives `errorOpen` so the alert keeps it while it collapses.
  const [error, setError] = useState("");
  const [errorOpen, setErrorOpen] = useState(false);
  const [refusedAtBuild, setRefusedAtBuild] = useState(null);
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
          check: detail.data.check,
          source: detail.data.source,
        }
      : null);
  const options = listed || !version ? versions : [version, ...versions];
  const preflight = useBuildPreflight(agent.id, chosen || null, {
    enabled: !!chosen || !list.isLoading,
  });
  const checkStatus = version?.check;
  const refetchPreflight = preflight.refetch;
  const seenCheck = useRef(checkStatus);
  useEffect(() => {
    const was = seenCheck.current;
    seenCheck.current = checkStatus;
    if (was === "pending" && checkStatus && checkStatus !== "pending") {
      refetchPreflight();
    }
  }, [checkStatus, refetchPreflight]);
  const blocked = !preflight.data?.ok;
  // The version the preflight checked, read on its own: its failure says what fixes it.
  const checkedId = preflight.data?.version_id ?? null;
  const checked = useAgentVersion(agent.id, checkedId, { pollCheck: true });
  const pendingVersion =
    checked.data?.check === "pending" ? checked.data : newestPending;
  const readingStep =
    pendingVersion?.checkStep ??
    (!version ? resolvedAgent.initialCheckStep ?? null : null);
  const agentStillReading = readingStep === "reading";
  const agentStillChecking = Boolean(pendingVersion || readingStep);
  const keyFailure = ["credentials_missing", "credentials_rejected"].includes(
    checked.data?.check === "failed" ? checked.data.checkFailure?.code : null,
  )
    ? checked.data.checkFailure
    : null;
  // A LiveKit or phone version without its prompt or dispatch name can't be
  // built; the preflight names it and says what to pick instead.
  const versionMissing =
    (preflight.data?.checks ?? []).find(versionMissingCheck) ?? null;
  const rejectedKeys =
    refusedAtBuild?.versionId === chosen
      ? refusedAtBuild.names
      : preflight.data?.invalid ?? [];
  const chosenValues = useAgentVersionValues(agent.id, chosen || null);
  const missingChoices = normaliseChoices(
    chosenValues.data?.missingRequiredChoices,
  );
  const choiceNameSet = new Set(missingChoices.flatMap((group) => group.names));
  const keyRows = valuesToUpdate(
    [...(preflight.data?.missing ?? []), ...(keyFailure?.missing ?? [])].filter(
      (name) => !choiceNameSet.has(String(name)),
    ),
    [...rejectedKeys, ...(keyFailure?.invalid ?? [])],
    [...(preflight.data?.credential_files ?? []), ...(keyFailure?.files ?? [])],
  );
  const production = versions.find((v) => v.isActive);
  // Which version this build uses, and whether it is the production one.
  const versionUsed = !version
    ? ""
    : version.isActive
      ? `This build uses ${version.label}, the production version.`
      : production
        ? `This build uses ${version.label}, which is not the production version (${production.label} is).`
        : `This build uses ${version.label}, which is not the production version.`;
  const savesOn =
    version && !version.isActive && production
      ? `Paste new values. They are saved on production (${production.label}) as a new version, and this build then uses that new version instead of ${version.label}.`
      : undefined;
  const managed = resolvedAgent.managedByEnvironment
    ? resolvedAgent.managedBy ?? {
        id: null,
        name: "the environment that made it",
      }
    : null;
  const waitingForManaged =
    needsDetailHydration &&
    agent.managedByEnvironment === undefined &&
    Boolean(agentDetailQuery.isLoading || agentDetailQuery.isPending);
  const showKeys =
    (keyRows.length > 0 || missingChoices.length > 0) &&
    !managed &&
    !waitingForManaged &&
    canEdit;
  const keysNode = useRef(null);
  const keysRef = useCallback((node) => {
    keysNode.current = node;
    node?.scrollIntoView?.({ block: "nearest" });
  }, []);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const retry = useRetryVersion(agent.id);
  const foundCheck = useFoundCheck(agent.id);
  const { enqueueSnackbar } = useSnackbar();
  const nextVersion = newVersionAction(resolvedAgent);
  const fixCtx = {
    versionId: checkedId,
    version: checked.data ?? null,
    // Only these sources make a version that is checked again from here.
    newVersion: ["sync", "upload", "edit"].includes(nextVersion.kind)
      ? nextVersion
      : null,
    hasOtherVersion: versions.some((v) => v.id !== checkedId),
    keysShown: showKeys,
    rejected: rejectedKeys,
    fetching: preflight.isFetching,
  };
  const fixButton = (label, props) => (
    <Button size="small" variant="outlined" color="inherit" {...props}>
      {label}
    </Button>
  );
  const fixAction = (fix) => {
    const label = fix.label ?? FIX_LABEL[fix.action];
    switch (fix.action) {
      case FIX.RETRY:
        return fixButton(label, {
          disabled: retry.isPending,
          onClick: () =>
            retry.mutate(
              { versionId: checkedId },
              {
                onError: (e) =>
                  enqueueSnackbar(errorMessage(e), { variant: "error" }),
              },
            ),
        });
      case FIX.NEW_VERSION:
        // The version it makes is the one to check and build next.
        return <NewVersionButton agent={resolvedAgent} onMade={setVersionId} />;
      case FIX.KEYS:
        return fixButton(label, {
          onClick: () => {
            keysNode.current?.scrollIntoView?.({
              block: "nearest",
              behavior: reduceMotion ? "auto" : "smooth",
            });
            keysNode.current?.querySelector("input, textarea")?.focus();
          },
        });
      case FIX.PICK_VERSION:
        return fixButton(label, { onClick: () => setVersionMenuOpen(true) });
      case FIX.AGENTS:
        return fixButton(label, {
          component: RouterLink,
          to: CONNECTED_AGENTS_PATH,
          onClick: onClose,
        });
      case FIX.CONFIRM:
        return (
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            <LoadingButton
              size="small"
              variant="outlined"
              color="inherit"
              loading={foundCheck.isPending}
              disabled={building}
              data-testid="build-env-found-check-confirm"
              onClick={() =>
                foundCheck.mutate(undefined, {
                  onError: (e) =>
                    enqueueSnackbar(errorMessage(e), { variant: "error" }),
                })
              }
            >
              {label}
            </LoadingButton>
            {fixAction({ action: FIX.DEFINITION })}
          </Stack>
        );
      case FIX.DEFINITION:
        return fixButton(label, {
          component: RouterLink,
          to: agentDetailPath(agent.id, "definition"),
          onClick: onClose,
        });
      default:
        return null;
    }
  };
  const confirmReady =
    canEdit &&
    (preflight.data?.checks ?? []).some(
      (check) =>
        check.name === "found_check" &&
        check.status === "pending" &&
        checkFix(check, fixCtx).action === FIX.CONFIRM,
    );
  const fixOf = (check) => {
    const fix = checkFix(check, fixCtx);
    if (EDIT_FIXES.has(fix.action) && !canEdit) {
      if (fix.action === FIX.CONFIRM) {
        return {
          text: `${sentence(fix.text)} Ask an editor to fix this.`,
          action: fixAction({ action: FIX.DEFINITION }),
        };
      }
      return {
        text: `${sentence(fix.text)} Ask an editor to fix this.`,
        action: null,
      };
    }
    // Only keys are changed in the environment that manages the agent.
    if (fix.action !== FIX.KEYS || !managed) {
      return { text: fix.text, action: fixAction(fix) };
    }
    return {
      text: fix.text,
      action: managed.id
        ? fixButton(`Open ${managed.name}`, {
            component: RouterLink,
            to: paths.dashboard.simulate.environments.detail(managed.id),
            onClick: onClose,
          })
        : null,
    };
  };
  const keysSaved = (saved) => {
    setRefusedAtBuild(null);
    setErrorOpen(false);
    setVersionId(saved.id);
    preflight.refetch();
  };
  // Nothing stops the build, so the person chooses: the button says so.
  const preflightChecks = preflight.data?.checks ?? [];
  const warned =
    !blocked &&
    (preflightChecks.some((check) => check.status === "warning") ||
      missingChoices.length > 0);
  const preflightHasFailure = preflightChecks.some(
    (check) =>
      check.status !== "ok" &&
      check.status !== "warning" &&
      !isPendingStatus(check.status),
  );
  const preflightInProgress =
    !preflightHasFailure &&
    preflightChecks.some((check) => check.status === "in_progress");
  const preflightPending =
    !preflightHasFailure &&
    !preflightInProgress &&
    preflightChecks.some((check) => check.status === "pending");
  const reason =
    !canEdit && rejectedKeys.length
      ? "Ask an editor to replace the rejected keys"
      : !canEdit
        ? "You don't have permission to build an environment."
        : !name.trim()
          ? "Name it first"
          : !scenarioCount
            ? `Scenarios must be between 1 and ${MAX_SCENARIO_COUNT}`
            : agentStillReading
              ? "This agent is still being read. Wait for reading to finish first."
              : !version
                ? preflightInProgress || agentStillChecking
                  ? "Wait for the checks to finish first"
                  : "Pick a version to build from"
                : versionMissing
                  ? VERSION_MISSING_CHECKS[versionMissing.name]
                  : preflight.isLoading
                    ? "Checking the version"
                    : preflight.isError
                      ? errorMessage(preflight.error)
                      : rejectedKeys.length
                        ? "Replace the rejected keys first"
                        : preflight.data && !preflight.data.ok
                          ? preflightInProgress
                            ? "Wait for the checks to finish first"
                            : preflightPending
                              ? confirmReady
                                ? "Confirm what we found first"
                                : "Complete the pending checks first"
                              : "Fix what the preflight found first"
                          : agentStillChecking
                            ? "Wait for the checks to finish first"
                            : "";
  const canBuild =
    canEdit &&
    !!version &&
    !!name.trim() &&
    !!scenarioCount &&
    !blocked &&
    !agentStillChecking &&
    !preflightInProgress &&
    !versionMissing &&
    !rejectedKeys.length &&
    !sources.blocked;

  const build = async (buildVersion, { holdUntilChecked = false } = {}) => {
    if (inFlight.current) return;
    inFlight.current = true;
    if (!buildKey.current) buildKey.current = harnessIdempotencyKey();
    setBuilding(true);
    setErrorOpen(false);
    try {
      const dto = await createHarnessJob(
        buildFromAgentPayload({
          agent,
          version: buildVersion,
          name: name.trim(),
          scenarioCount,
          parallelism: DEFAULT_PARALLELISM,
          testFocus,
          sourceSelection: sources.selection,
          holdUntilChecked,
        }),
        buildKey.current,
      );
      queryClient.invalidateQueries({
        queryKey: agentDetailQueryKey(agent.id),
      });
      onBuilding?.(dto.job.job_id);
      takeReturnToTopic(dto.job.job_id);
      onClose();
      navigate(paths.dashboard.simulate.environments.detail(dto.job.job_id));
    } catch (e) {
      const spent = e?.error === "idempotency_conflict";
      if (spent) buildKey.current = harnessIdempotencyKey();
      setBuilding(false);
      if (buildVersion.id !== chosen) {
        setRefusedAtBuild(null);
        setVersionId(buildVersion.id);
      }
      const refused = refusedKeysOf(e);
      if (refused.length) {
        buildKey.current = harnessIdempotencyKey();
        setRefusedAtBuild({ versionId: buildVersion.id, names: refused });
        return;
      }
      setError(spent ? SPENT_KEY_TEXT : errorMessage(e));
      setErrorOpen(true);
    } finally {
      inFlight.current = false;
    }
  };
  const buildOnSaved = (data) => {
    const savedId = data?.version?.id ?? data?.result?.version?.id;
    if (!savedId) return;
    buildKey.current = harnessIdempotencyKey();
    build({ ...version, id: savedId }, { holdUntilChecked: true });
  };

  return (
    <ClosableDialog
      open={open}
      disableEscapeKeyDown={building}
      onClose={() => {
        if (building) return;
        onClose();
      }}
      aria-labelledby="build-env-dialog-title"
      PaperProps={{
        sx: {
          borderRadius: 2,
          maxWidth: 560,
          width: "100%",
          maxHeight: "calc(100vh - 64px)",
          bgcolor: "background.paper",
          backgroundImage: "none",
          border: "1px solid",
          borderColor: "divider",
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
        },
      }}
    >
      <Box sx={{ px: 3, pt: 2.5, pb: 1, pr: 6, flexShrink: 0 }}>
        <Typography
          id="build-env-dialog-title"
          sx={{ typography: "m3", fontWeight: 600 }}
        >
          {`Build an environment for ${agent.name}`}
        </Typography>
      </Box>

      <Box sx={{ overflowY: "auto", minHeight: 0, flex: 1 }}>
        <Stack spacing={2} sx={{ px: 3, py: 2 }}>
          <LabeledField id="build-env-name" label="Name" required>
            <TextField
              id="build-env-name"
              size="small"
              fullWidth
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ "data-testid": "build-env-name" }}
              InputProps={{ sx: { typography: "s2" } }}
            />
          </LabeledField>

          <BuildTestField value={testFocus} onChange={setTestFocus} />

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
                SelectProps={{
                  displayEmpty: true,
                  renderValue: chosen
                    ? undefined
                    : () =>
                        pendingVersions[0]
                          ? `${pendingVersions[0].label} ${readingNote(pendingVersions[0])}`
                          : "No ready version yet",
                  open: versionMenuOpen,
                  onOpen: () => setVersionMenuOpen(true),
                  onClose: () => setVersionMenuOpen(false),
                }}
                inputProps={{ "data-testid": "build-env-version" }}
                InputProps={{ sx: { typography: "s2" } }}
              >
                {options.map((v) => (
                  <MenuItem key={v.id} value={v.id} sx={{ typography: "s2" }}>
                    <Box
                      component="span"
                      sx={{ fontFamily: MONO, fontWeight: 600 }}
                    >
                      {v.label}
                    </Box>
                    {v.isActive && (
                      <Box
                        component="span"
                        sx={{ color: "text.subtitle", ml: 1 }}
                      >
                        in production
                      </Box>
                    )}
                  </MenuItem>
                ))}
                {pendingVersions
                  .filter((v) => !options.some((o) => o.id === v.id))
                  .map((v) => (
                    <MenuItem
                      key={`pending-${v.id}`}
                      value={`pending-${v.id}`}
                      disabled
                      data-testid="build-env-version-pending"
                      sx={{ typography: "s2" }}
                    >
                      <Box
                        component="span"
                        sx={{ fontFamily: MONO, fontWeight: 600 }}
                      >
                        {v.label}
                      </Box>
                      <Box
                        component="span"
                        sx={{ color: "text.subtitle", ml: 1 }}
                      >
                        {readingNote(v)}
                      </Box>
                    </MenuItem>
                  ))}
                {list.hasNextPage && (
                  <MenuItem
                    value={LOAD_OLDER}
                    disabled={list.isFetchingNextPage}
                    sx={{ typography: "s2" }}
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
              required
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
                InputProps={{
                  sx: {
                    typography: "s2",
                    fontVariantNumeric: "tabular-nums",
                  },
                }}
              />
            </LabeledField>
          </Stack>

          {version && (
            <Typography
              data-testid="build-env-version-used"
              sx={{ typography: "s3", color: "text.secondary", mt: -1 }}
            >
              {versionUsed}
            </Typography>
          )}

          {versionMissing && (
            <Alert severity="warning" data-testid="build-env-version-warning">
              {versionMissing.message}
            </Alert>
          )}

          <BuildSourceFields sources={sources} disabled={building} />

          <PreflightCard
            preflight={preflight}
            warned={warned}
            isRefreshing={Boolean(preflight.isFetching || list.isFetching)}
            onRerun={() => {
              preflight.refetch?.();
              list.refetch?.();
            }}
            fixOf={fixOf}
            confirmReady={confirmReady}
          />

          {!isPhone && !waitingForDetail && projectStateKnown && (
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

          {rejectedKeys.length > 0 && managed && (
            <Alert severity="error" data-testid="build-env-managed-keys">
              {`The provider rejected ${rejectedKeys.join(", ")}. ${
                managed.name
              } manages this agent, so its keys are changed there. `}
              {managed.id && (
                <Link
                  component={RouterLink}
                  to={paths.dashboard.simulate.environments.detail(managed.id)}
                  onClick={onClose}
                >
                  Open {managed.name}
                </Link>
              )}
            </Alert>
          )}
          {showKeys && (
            // Scrolled into view with room to spare above the footer's line.
            <Box ref={keysRef} sx={{ scrollMarginBottom: "16px" }}>
              <AgentKeysForm
                key={[
                  ...keyRows.map((row) => row.name),
                  ...missingChoices.map((group) => group.label),
                ].join(",")}
                agentId={agent.id}
                rows={keyRows}
                choiceGroups={missingChoices}
                onReady={keysSaved}
                onSaved={
                  refusedAtBuild?.versionId === chosen
                    ? buildOnSaved
                    : undefined
                }
                disabled={building}
                savesOn={savesOn}
                missingOptional
              />
            </Box>
          )}

          {!showKeys && missingChoices.length > 0 && (
            <Alert severity="warning" data-testid="build-env-missing-choices">
              {`This version has no value for: ${missingChoices
                .map(missingChoiceText)
                .join("; ")}. You can still build.`}
            </Alert>
          )}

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

      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        spacing={1}
        sx={{
          px: 3,
          py: 1.75,
          borderTop: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Button
          size="small"
          color="inherit"
          disabled={building}
          onClick={onClose}
          sx={{ color: "text.secondary" }}
        >
          Cancel
        </Button>
        <Tooltip arrow title={reason || ""}>
          <span>
            <LoadingButton
              loading={building}
              variant="contained"
              color="primary"
              size="small"
              disabled={!canBuild}
              onClick={() => build(version)}
            >
              {warned ? "Build anyway" : "Build environment"}
            </LoadingButton>
          </span>
        </Tooltip>
      </Stack>
    </ClosableDialog>
  );
}

BuildEnvironmentDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialTestFocus: PropTypes.string,
  onBuilding: PropTypes.func,
};
