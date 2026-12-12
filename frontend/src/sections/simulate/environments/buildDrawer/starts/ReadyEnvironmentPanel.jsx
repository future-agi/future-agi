import PropTypes from "prop-types";
import {
  startTransition,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Menu,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import {
  createHarnessAdaptation,
  createHarnessCustomization,
} from "src/api/harness/releases";
import { harnessJobQuery } from "src/api/simulate-environments/environment";
import {
  containerImageRuntimeLabel,
  formatInspectDate,
  shortImageDigest,
} from "src/api/simulate-environments/containerImageWorlds";
import { useAgentDetail } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import AgentTracingProjectNote from "src/sections/agent-playground/connected/detail/AgentTracingProjectNote";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import {
  formatRepeatsMetric,
  graderLabelOf,
} from "../../benchmarks/benchmarkCopy";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import { BTN_SX, INPUT_SX, T12, T13 } from "../drawerStyles";
import { MONO } from "../forms/formBits";
import { modalityOfWorld } from "../worlds";
import ReadyAgentConnectSidebar, {
  READY_CONNECT_PARAM,
} from "./ReadyAgentConnectSidebar";
import AgentPicker, { useWorldAgents } from "./AgentPicker";
import { StartCard } from "./startBits";
import WorldFitReport from "./WorldFitReport";
import AdaptProgress from "./AdaptProgress";
import { adaptSteps } from "./adaptSteps";
import { useAdaptedVersion, useFit } from "./useAgentFit";
import BuildSourceFields from "../forms/shared/BuildSourceFields";
import useBuildSources from "../forms/shared/useBuildSources";
import { fitVerdict, pairedRows, pairingOf } from "./worldFit";

const footSx = {
  px: 2,
  py: 1.5,
  borderTop: "1px solid",
  borderColor: "divider",
};

// How many of a list the summary shows before "N more".
const SHOWN = 4;

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function Row({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2,
        py: 1.25,
        // A line under each row but the last: the card's head already draws the
        // line above the first one.
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-child": { borderBottom: "none" },
      }}
    >
      <Typography
        sx={{ ...T13, color: "text.secondary", width: 104, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Box sx={{ ...T13, minWidth: 0, flex: 1 }}>{children}</Box>
    </Stack>
  );
}
Row.propTypes = { label: PropTypes.string, children: PropTypes.node };

const firstOf = (items, more) =>
  items.length > SHOWN
    ? `${items.slice(0, SHOWN).join(", ")} and ${items.length - SHOWN} more`
    : items.join(", ") || more;

/* World: what the environment is, in one line each, and its sections in full on request. */
function WorldTab({ world, onUse }) {
  const [details, setDetails] = useState(false);
  const isLockedBenchmark = Boolean(world.benchmarkRelease?.isLocked);
  const tables = Object.entries(world.records).filter(([, n]) => n > 0);
  const imageProvenance = world.containerImage || null;
  const sourceLabel = world.benchmarkRelease
    ? "Public benchmark"
    : imageProvenance
      ? "Private container image"
      : "Future AGI catalogue";
  const hasDetails =
    tables.length > 0 ||
    world.toolList.length > 0 ||
    world.rules.length > 0 ||
    world.apps.length > 0;
  const inspectedDate = imageProvenance?.inspectedAt
    ? formatInspectDate(imageProvenance.inspectedAt)
    : null;
  const runtimeLabel = imageProvenance?.runtime
    ? containerImageRuntimeLabel(imageProvenance.runtime)
    : null;
  return (
    <Stack spacing={2}>
      {world.lock && (
        <Alert
          severity="info"
          icon={<Iconify icon="solar:lock-keyhole-linear" width={18} />}
        >
          Locked release · Train {world.lock.train} · Test {world.lock.test}{" "}
          tasks. The source tasks and scoring checks are fixed.
          {isLockedBenchmark
            ? " Copy to edit creates an unlocked private copy."
            : " Customize creates an unlocked private copy."}
        </Alert>
      )}
      {world.copyOf && !world.lock && (
        <Alert severity="info">
          This is an unlocked private copy. Its scores have a separate baseline
          from the source release.
        </Alert>
      )}
      <Box>
        {world.tagline && (
          <Typography sx={{ ...T13 }}>{world.tagline}</Typography>
        )}
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.5 }}>
          {`${sourceLabel} · release ${world.digest.slice(7, 19)} · ${world.suite.name}`}
        </Typography>
        {world.exampleRequests[0] && (
          <Typography
            sx={{
              ...T13,
              mt: 1.25,
              pl: 1.5,
              borderLeft: "2px solid",
              borderColor: "divider",
              color: "text.secondary",
            }}
          >
            {`"${world.exampleRequests[0]}"`}
          </Typography>
        )}
      </Box>

      <StartCard title="In this world">
        <Row label="Records">
          {firstOf(
            tables.map(([t, n]) => `${t.replace(/_/g, " ")} ${n}`),
            "None seeded",
          )}
        </Row>
        <Row label="Tools">
          {firstOf(
            world.toolList.map((t) => t.name),
            "None",
          )}
        </Row>
        <Row label="Rules">
          {`${plural(world.rules.length, "rule")} for the agent, each graded`}
        </Row>
        {world.apps.length > 0 && (
          <Row label="Apps">
            {world.apps
              .map((a) => `${a.label} (${plural(a.records, "record")})`)
              .join(" · ")}
          </Row>
        )}
        <Row label={isLockedBenchmark ? "Tasks" : "Scenarios"}>
          {`${world.scenarioCount} in the base suite, each proved on this world`}
        </Row>
        {imageProvenance?.digest && (
          <Row label="Image digest">
            <Tooltip
              arrow
              title={imageProvenance.imageRef || imageProvenance.digest}
            >
              <Typography
                component="span"
                tabIndex={0}
                sx={{ ...T13, fontFamily: MONO, display: "inline-block" }}
              >
                {shortImageDigest(imageProvenance.digest)}
              </Typography>
            </Tooltip>
          </Row>
        )}
        {runtimeLabel && <Row label="Runtime">{runtimeLabel}</Row>}
        {inspectedDate && <Row label="Inspected">{inspectedDate}</Row>}
      </StartCard>

      {hasDetails && (
        <Button
          size="small"
          color="inherit"
          onClick={() => setDetails((d) => !d)}
          endIcon={
            <Iconify
              icon={
                details
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={14}
            />
          }
          sx={{ ...BTN_SX, alignSelf: "flex-start", color: "text.secondary" }}
        >
          {details ? "Hide details" : "Show details"}
        </Button>
      )}

      {hasDetails && details && (
        <Stack spacing={2}>
          {tables.length > 0 && (
            <StartCard
              title="Seeded records"
              subtitle="Synthetic. The world never touches production."
            >
              {tables.map(([table, count]) => (
                <Row key={table} label={table.replace(/_/g, " ")}>
                  {count.toLocaleString()}
                </Row>
              ))}
            </StartCard>
          )}
          {world.toolList.length > 0 && (
            <StartCard title="Tools">
              {world.toolList.map((tool) => (
                <Row
                  key={tool.name}
                  label={tool.mutates_state ? "Changes" : "Reads"}
                >
                  <Typography
                    component="span"
                    sx={{ ...T13, fontFamily: "monospace" }}
                  >
                    {tool.name}
                  </Typography>
                  {tool.description && (
                    <Typography sx={{ ...T12, color: "text.secondary" }}>
                      {tool.description}
                    </Typography>
                  )}
                </Row>
              ))}
            </StartCard>
          )}
          {world.rules.length > 0 && (
            <StartCard title="Rules the agent is graded on">
              {world.rules.map((rule) => (
                <Row key={rule.id} label={rule.id.replace(/_/g, " ")}>
                  {rule.text}
                </Row>
              ))}
            </StartCard>
          )}
          {world.apps.map((app) => (
            <StartCard
              key={app.capability}
              title={app.label}
              subtitle={app.server}
            >
              <Row label="Tools">{app.tools.join(", ")}</Row>
              <Row label="Records">{app.records.toLocaleString()}</Row>
            </StartCard>
          ))}
        </Stack>
      )}

      <Stack direction="row" justifyContent="flex-end" sx={{ pt: 0.5 }}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={onUse}
          endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
          sx={BTN_SX}
        >
          Use with my agent
        </Button>
      </Stack>
    </Stack>
  );
}
WorldTab.propTypes = {
  world: PropTypes.object.isRequired,
  onUse: PropTypes.func.isRequired,
};

const suiteLabel = (suite) =>
  suite.name.endsWith("_base") ? "Base suite" : suite.name;

// What running the measurable cases waits for, in the order the adaptation does it.
const preparingSteps = (lockedBenchmark) => [
  { key: "reading", label: "Reading your agent" },
  {
    key: "mapping",
    label: lockedBenchmark
      ? "Mapping arguments and checking them on every task"
      : "Mapping arguments and checking them on every case",
  },
  { key: "starting", label: "Starting the run" },
];
const STEP_OF_STATE = { queued: 0, provisioning: 0, running: 1 };

// A run starts just after its adaptation completes; how long it is waited for, and how often.
const RUN_WAIT_MS = 30000;
const RUN_POLL_MS = 2000;
const ENDED = ["failed", "canceled"];

/* Run the measurable cases: the adaptation is drafted and checked without a session, then its
   run opens. The environment page is never shown. */
function Preparing({ jobId, lockedBenchmark = false, onFailed, onClose }) {
  const navigate = useNavigate();
  const jobQuery = harnessJobQuery(jobId);
  const { data, error, isError, refetch } = useQuery({
    ...jobQuery,
    // The poll stops when the job ends; a completed one is read on until its run shows.
    refetchInterval: (query) =>
      jobQuery.refetchInterval?.(query) ||
      (query.state.data?.status?.state === "completed" ? RUN_POLL_MS : false),
  });
  const result = data?.job?.metadata?.adaptation_result;
  const status = data?.status;
  const completed = status?.state === "completed";
  const run = result?.run;
  const refused = result?.compose?.message;
  const notStarted = result?.run_failure?.message || result?.run_failure?.code;
  const compositionId = result?.composition_id;
  const failure = status?.failure?.message;
  const ended = ENDED.includes(status?.state);
  const current = STEP_OF_STATE[status?.state] ?? (result ? 2 : 0);
  useEffect(() => {
    if (run) {
      startTransition(() =>
        navigate(
          paths.dashboard.simulate.environments.execution(
            compositionId,
            run.run_test_id,
            run.test_execution_id,
          ),
        ),
      );
    } else if (ended) {
      onFailed(failure || "Preparing your run failed");
    } else if (completed && refused) {
      onFailed(`Your run can't start: ${refused}`);
    } else if (completed && notStarted) {
      onFailed(
        `Your environment is ready, but its run didn't start: ${notStarted}`,
        compositionId,
      );
    }
  }, [
    run,
    ended,
    failure,
    completed,
    refused,
    notStarted,
    compositionId,
    navigate,
    onFailed,
  ]);
  const [waitExpired, setWaitExpired] = useState(false);
  const overdue = completed && !run && !refused && !notStarted;
  useEffect(() => {
    if (!overdue) return undefined;
    // Elapsed time is not a run outcome. Keep polling this job with the original
    // operation intact until the server confirms a run or an explicit failure.
    const timer = setTimeout(() => setWaitExpired(true), RUN_WAIT_MS);
    return () => clearTimeout(timer);
  }, [overdue]);
  return (
    <Stack spacing={0.75}>
      <Stack spacing={0.75} role="status" aria-label="Preparing your run">
        <Typography sx={{ ...T13, fontWeight: 600 }}>
          Preparing your run
        </Typography>
        {preparingSteps(lockedBenchmark).map((step, index) => (
          <Stack key={step.key} direction="row" spacing={1} alignItems="center">
            <Iconify
              icon={
                index < current
                  ? "solar:check-circle-linear"
                  : index === current
                    ? "solar:refresh-circle-linear"
                    : "solar:record-circle-linear"
              }
              width={16}
              sx={{
                color: index < current ? "status.success.fg" : "text.tertiary",
              }}
            />
            <Typography
              sx={{
                ...T12,
                color: index === current ? "text.primary" : "text.secondary",
              }}
            >
              {step.label}
            </Typography>
          </Stack>
        ))}
      </Stack>
      {overdue && waitExpired && (
        <Alert severity="info" sx={{ ...T12 }}>
          Run status is not confirmed yet. Still checking the original run.
        </Alert>
      )}
      {isError && (
        <Alert
          severity="error"
          sx={{ ...T12 }}
          action={
            <Button size="small" color="inherit" onClick={() => refetch()}>
              Retry
            </Button>
          }
        >
          {`Couldn't read how your run is going: ${errorMessage(error)}`}
        </Alert>
      )}
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          This keeps going if you close it. Its environment shows in My
          environments once it&apos;s ready.
        </Typography>
        <Button size="small" color="inherit" onClick={onClose} sx={BTN_SX}>
          Close
        </Button>
      </Stack>
    </Stack>
  );
}
Preparing.propTypes = {
  jobId: PropTypes.string.isRequired,
  lockedBenchmark: PropTypes.bool,
  // (message, the environment it made if any)
  onFailed: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

/*
  Use with my agent (env-world-use-agent, env-world-agent-picked, env-world-no-match): pick a
  connected agent and see how it fits, the world's tools paired with its own and the cases that
  pairing measures. Run the measurable cases straight away, or Adapt to my agent: its design
  opens at once, and nothing is built until it's approved.
*/
function UseTab({ world, onBusyChange, onOtherWorld }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { canEdit, canRun } = useSimulationAccess();
  const isLockedBenchmark = Boolean(world.benchmarkRelease?.isLocked);
  const displayWorldName =
    (isLockedBenchmark && world.benchmarkRelease?.benchmarkName) || world.name;
  const benchmarkGrader = isLockedBenchmark
    ? graderLabelOf(
        world.benchmarkRelease?.graderKind,
        world.benchmarkRelease?.graderLabel,
      )
    : null;
  const modality = modalityOfWorld(world);
  const [connectParams, setConnectParams] = useSearchParams();
  const connecting = Boolean(connectParams.get(READY_CONNECT_PARAM));
  const [connectedId, setConnectedId] = useState(null);
  const { data: connected, error: connectedError } =
    useAgentDetail(connectedId);
  const { agents: listedAgents, isLoading } = useWorldAgents(modality, {
    persistedOnly: true,
  });
  // A previously connected agent can be outside the first page of the list.
  const agents =
    connected?.agentType === modality &&
    !listedAgents.some((a) => a.id === connected.id)
      ? [{ ...connected, modality: connected.agentType }, ...listedAgents]
      : listedAgents;
  const [agentId, setAgentId] = useState(null);
  const [linkedByAgent, setLinkedByAgent] = useState({});
  const agent = agents.find((a) => a.id === agentId) || null;
  const agentDetailQuery = useAgentDetail(agentId, {
    enabled: Boolean(
      !isLockedBenchmark && agentId && agent?.observeProject === undefined,
    ),
  });
  const resolvedAgent = agent
    ? agentDetailQuery.data
      ? { ...agent, ...agentDetailQuery.data }
      : agent
    : null;
  const effectiveProject =
    resolvedAgent?.observeProject ??
    (agentId ? linkedByAgent[agentId] ?? null : null);
  const effectiveAgent = resolvedAgent
    ? effectiveProject
      ? { ...resolvedAgent, observeProject: effectiveProject }
      : resolvedAgent
    : null;
  const waitingForProject = Boolean(
    agent && agent.observeProject === undefined && agentDetailQuery.isLoading,
  );
  const projectStateKnown = Boolean(
    agent &&
      (agent.observeProject !== undefined ||
        Boolean(agentDetailQuery.data) ||
        Boolean(agentId && linkedByAgent[agentId])),
  );
  const {
    version,
    isLoading: versionLoading,
    error: versionsError,
    refetch: refetchVersions,
  } = useAdaptedVersion(agentId);
  const suites = world.release?.suites?.length
    ? world.release.suites
    : [world.suite];
  const [suiteId, setSuiteId] = useState(world.suite.id);
  const suite = suites.find((one) => one.id === suiteId) || suites[0];
  const [suiteAnchor, setSuiteAnchor] = useState(null);
  // The pairing the person changed for this version (null: the suggestion).
  const [edited, setEdited] = useState({ versionId: null, pairing: null });
  const versionId = agent ? version?.id || null : null;
  const pairing = edited.versionId === versionId ? edited.pairing : null;
  const fitQuery = useFit({
    suiteId: suite.id,
    agentVersionId: versionId,
    pairing,
  });
  // The rows show the person's pairing at once; the count follows it.
  const fit = fitQuery.fit && {
    ...fitQuery.fit,
    rows: pairedRows(fitQuery.fit, pairing),
  };
  // The run being prepared.
  const [job, setJob] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  // { message, compositionId }: what went wrong, and the environment it still made.
  const [error, setError] = useState(null);
  // One key per choice, so a retried click cannot start a second adaptation. An adaptation that
  // ended without its run, or a key already spent, takes a new one.
  const [attempt, setAttempt] = useState(0);
  const keys = useMemo(
    () => ({ review: harnessIdempotencyKey(), run: harnessIdempotencyKey() }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [versionId, suiteId, pairing, attempt],
  );
  // Leaving the tab never leaves the drawer locked.
  const reportBusy = useRef(onBusyChange);
  useEffect(() => {
    reportBusy.current = onBusyChange;
  }, [onBusyChange]);
  useEffect(() => () => reportBusy.current?.(false), []);

  const choose = (id) => {
    setAgentId(id);
    setEdited({ versionId: null, pairing: null });
    setError(null);
  };
  const pair = (worldTool, agentTool) =>
    setEdited((was) => {
      const before =
        (was.versionId === versionId && was.pairing) || pairingOf(fit.rows);
      // One agent tool may stand in for several world tools (a coarse tool), so it
      // keeps its other pairs.
      const next = { ...before, [worldTool]: agentTool };
      return { versionId, pairing: next };
    });
  const stopped = useCallback(
    (failure) => {
      setJob(null);
      setSubmitting(false);
      setError(failure);
      onBusyChange?.(false);
    },
    [onBusyChange],
  );
  const runFailed = useCallback(
    (message, compositionId = null) => {
      setAttempt((n) => n + 1);
      stopped({ message, compositionId });
    },
    [stopped],
  );

  const start = async (mode) => {
    setSubmitting(true);
    onBusyChange?.(true);
    setError(null);
    try {
      const created = await createHarnessAdaptation({
        suite_id: suite.id,
        agent_version_id: version.id,
        name: `${displayWorldName} · ${agent.name}`,
        idempotency_key: keys[mode],
        pairing: pairingOf(fit.rows),
        mode,
      });
      queryClient.invalidateQueries({ queryKey: ["harness-jobs"] });
      const adaptationResult = created.job?.metadata?.adaptation_result;
      if (mode === "review") {
        onBusyChange?.(false);
        const targetId = adaptationResult?.composition_id || created.job.job_id;
        startTransition(() =>
          navigate(paths.dashboard.simulate.environments.detail(targetId)),
        );
      } else if (
        adaptationResult?.composition_id &&
        adaptationResult?.run?.run_test_id &&
        adaptationResult?.run?.test_execution_id
      ) {
        onBusyChange?.(false);
        startTransition(() =>
          navigate(
            paths.dashboard.simulate.environments.execution(
              adaptationResult.composition_id,
              adaptationResult.run.run_test_id,
              adaptationResult.run.test_execution_id,
            ),
          ),
        );
      } else {
        setJob({ id: created.job.job_id });
      }
    } catch (requestError) {
      if (requestError?.error === "idempotency_conflict")
        setAttempt((n) => n + 1);
      stopped({ message: errorMessage(requestError) });
    }
  };

  const { verdict, none, measurable, requiresMappingReview } =
    fit && fitQuery.counted ? fitVerdict(fit) : {};
  // An agent with no tools of its own has nothing to pair when the world requires tools.
  // Locked public benchmarks bind canonical world tools directly on the backend, so zero-tool
  // or partial-tool user agents can always connect and run.
  const noAgentTools =
    !isLockedBenchmark &&
    Boolean(fit && fitQuery.counted) &&
    (fit.rows || []).length > 0 &&
    !(fit.agent_tools || []).length;
  const blocked = !agent
    ? null
    : versionsError && !version
      ? { adapting: true }
      : versionLoading
        ? { adapting: true }
        : !version
          ? { text: "This agent has no version to use yet" }
          : fitQuery.reading || !fit
            ? { adapting: true }
            : fitQuery.error
              ? { error: errorMessage(fitQuery.error), retry: fitQuery.retry }
              : null;
  // While the environment is adapted to the agent: each step as it goes, and the one that
  // failed and why.
  const adaptStepsShown = blocked?.adapting
    ? adaptSteps({
        version:
          versionsError && !version
            ? {
                failed: `Couldn't read the agent's versions: ${errorMessage(versionsError)}`,
              }
            : versionLoading
              ? "running"
              : "done",
        progress: version ? fitQuery.progress : null,
        fitRunning: Boolean(version) && (fitQuery.running || fitQuery.reading),
        error:
          fitQuery.error && !fitQuery.reading
            ? errorMessage(fitQuery.error)
            : null,
      }).map((step) =>
        // A just-connected code agent's tools are still being read: not a failure yet.
        fitQuery.reading && step.key === "agent"
          ? {
              ...step,
              state: "running",
              detail: "Your agent's code is still being read",
            }
          : step,
      )
    : null;
  const waiting = !fit || !fitQuery.counted || Boolean(blocked) || submitting;
  // Fewer than half the cases measurable: Run stays the primary action; its tooltip says how few count.
  const fewMeasurable =
    verdict === "partial" && Boolean(fit) && measurable * 2 < fit.total;
  const runTip = isLockedBenchmark
    ? ""
    : requiresMappingReview
      ? "Required tool inputs are missing. Adapt to review the mapping, or change the pairing or agent before running."
      : none
        ? "Nothing can be measured yet. Pair a world tool, or choose another world."
        : fewMeasurable
          ? `Only ${measurable} of ${plural(fit.total, "case")} can be measured.`
          : "";

  return (
    <>
      <ReadyAgentConnectSidebar
        worldId={world.id}
        modality={modality}
        onBusyChange={onBusyChange}
        onConnected={(id) => {
          setConnectedId(id);
          choose(id);
        }}
      />
      <Box sx={{ display: connecting ? "none" : undefined }}>
        <StartCard title="Use it with your agent">
          <Stack sx={{ p: 2 }} spacing={2}>
            <AgentPicker
              agents={agents}
              isLoading={isLoading}
              value={agentId}
              onChange={choose}
              modality={modality}
              disabled={submitting}
              onConnect={() =>
                setConnectParams(
                  (previous) => {
                    const next = new URLSearchParams(previous);
                    next.set(READY_CONNECT_PARAM, "new");
                    return next;
                  },
                  { replace: true },
                )
              }
              subtitle={`Choose a ${modality === "voice" ? "voice" : "chat"} agent, or connect one here.`}
            />
            {connectedId === agentId &&
              connected &&
              connected.agentType !== modality && (
                <Alert severity="info">
                  Your agent was connected, but this world requires a{" "}
                  {modality === "voice" ? "voice" : "chat"} agent. Choose a
                  compatible agent.
                </Alert>
              )}
            {connectedError && !agent && (
              <Alert severity="error">
                Your agent was connected, but we couldn&apos;t reload it.
                Refresh to select it.
              </Alert>
            )}
            {!isLockedBenchmark &&
              effectiveAgent &&
              projectStateKnown &&
              !waitingForProject && (
                <AgentTracingProjectNote
                  agent={effectiveAgent}
                  canEdit={canEdit}
                  showObservabilitySwitch={false}
                  onLinked={(proj) =>
                    setLinkedByAgent((prev) => ({
                      ...prev,
                      [effectiveAgent.id]: proj,
                    }))
                  }
                />
              )}
            {fit && (
              <WorldFitReport
                agentName={agent.name}
                fit={fit}
                counting={!fitQuery.counted}
                disabled={submitting}
                lockedBenchmark={isLockedBenchmark}
                onPair={pair}
                onOtherWorld={onOtherWorld}
              />
            )}
            {blocked?.text && (
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                {blocked.text}
              </Typography>
            )}
            {adaptStepsShown && (
              <AdaptProgress
                agentName={agent.name}
                steps={adaptStepsShown}
                onRetry={
                  versionsError && !version ? refetchVersions : fitQuery.retry
                }
              />
            )}
            {blocked?.error && (
              <Alert
                severity="error"
                sx={{ ...T12 }}
                action={
                  <Button
                    size="small"
                    color="inherit"
                    onClick={() => blocked.retry()}
                  >
                    Retry
                  </Button>
                }
              >
                {blocked.error}
              </Alert>
            )}
            <Stack
              spacing={0.75}
              sx={{ pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}
            >
              <Typography sx={{ ...T12, color: "text.tertiary" }}>
                Review before you adopt
              </Typography>
              {version && (
                <Line
                  label="Agent version"
                  value={version.version_name_display || version.version_name}
                />
              )}
              <Line
                label="Copied"
                value={[
                  world.recordCount != null &&
                    `${world.recordCount.toLocaleString()} seeded rows`,
                  plural(
                    suite.scenario_count,
                    isLockedBenchmark ? "task" : "scenario",
                  ),
                  `release ${world.releaseName}`,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              />
              {isLockedBenchmark && world.benchmarkRelease?.repeats != null && (
                <Line
                  label="Repeats"
                  value={`${formatRepeatsMetric(
                    world.benchmarkRelease.repeats,
                    world.benchmarkRelease.metricName,
                  )} · locked by benchmark release`}
                />
              )}
              {isLockedBenchmark && benchmarkGrader && (
                <Line label="Grader" value={benchmarkGrader} />
              )}
              <Line
                label="Visibility"
                value="Private to this workspace. The release stays unchanged."
              />
            </Stack>
            {error && (
              <Alert
                severity={error.compositionId ? "warning" : "error"}
                sx={{ ...T12 }}
                action={
                  error.compositionId && (
                    <Button
                      size="small"
                      color="inherit"
                      onClick={() =>
                        startTransition(() =>
                          navigate(
                            paths.dashboard.simulate.environments.detail(
                              error.compositionId,
                            ),
                          ),
                        )
                      }
                    >
                      Open environment
                    </Button>
                  )
                }
              >
                {error.message}
              </Alert>
            )}
            {job && (
              <Preparing
                jobId={job.id}
                lockedBenchmark={isLockedBenchmark}
                onFailed={runFailed}
                onClose={() => stopped(null)}
              />
            )}
          </Stack>
          <Stack direction="row" alignItems="center" spacing={1.5} sx={footSx}>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              <Box
                component="span"
                sx={{ color: "text.primary", fontWeight: 500 }}
              >
                {plural(
                  suite.scenario_count,
                  isLockedBenchmark ? "task" : "scenario",
                )}
              </Box>
              {` · ${suiteLabel(suite)} · `}
              <ButtonBase
                disabled={submitting}
                onClick={(event) => setSuiteAnchor(event.currentTarget)}
                sx={{
                  ...T12,
                  fontWeight: 500,
                  color: "text.primary",
                  textDecoration: "underline",
                  textUnderlineOffset: 3,
                  verticalAlign: "baseline",
                }}
              >
                Change
              </ButtonBase>
            </Typography>
            <Menu
              anchorEl={suiteAnchor}
              open={Boolean(suiteAnchor)}
              onClose={() => setSuiteAnchor(null)}
            >
              {suites.map((one) => (
                <MenuItem
                  key={one.id}
                  selected={one.id === suite.id}
                  onClick={() => {
                    setSuiteId(one.id);
                    setSuiteAnchor(null);
                  }}
                  sx={{ ...T13, gap: 2 }}
                >
                  <Box component="span" sx={{ flex: 1 }}>
                    {suiteLabel(one)}
                  </Box>
                  <Box
                    component="span"
                    sx={{
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {one.scenario_count}
                  </Box>
                </MenuItem>
              ))}
            </Menu>
            <Box flex={1} />
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
              <Tooltip
                arrow
                title={
                  canEdit && noAgentTools
                    ? "This agent has no tools of its own to pair with this world's. Add tools to it, or choose another agent."
                    : ""
                }
              >
                <span>
                  <Button
                    variant="outlined"
                    size="small"
                    color="inherit"
                    disabled={waiting || !canEdit || noAgentTools}
                    onClick={() => start("review")}
                    sx={{ ...BTN_SX, whiteSpace: "nowrap" }}
                  >
                    {isLockedBenchmark ? "Connect agent" : "Adapt to my agent"}
                  </Button>
                </span>
              </Tooltip>
            </ViewerLock>
            <ViewerLock
              locked={!canEdit || !canRun}
              title={WORKSPACE_COPY.viewer[canEdit ? "run" : "create"]}
            >
              <Tooltip arrow title={canEdit && canRun ? runTip : ""}>
                <span>
                  <Button
                    variant="contained"
                    size="small"
                    color="primary"
                    disabled={
                      waiting ||
                      (!isLockedBenchmark && (none || requiresMappingReview)) ||
                      !canEdit ||
                      !canRun
                    }
                    onClick={() => start("run")}
                    startIcon={<Iconify icon="solar:play-bold" width={14} />}
                    sx={{ ...BTN_SX, whiteSpace: "nowrap" }}
                  >
                    {isLockedBenchmark
                      ? "Connect and run"
                      : !requiresMappingReview && verdict === "partial"
                        ? `Run the ${plural(measurable, "measurable case")}`
                        : "Run the same cases"}
                  </Button>
                </span>
              </Tooltip>
            </ViewerLock>
          </Stack>
        </StartCard>
      </Box>
    </>
  );
}
UseTab.propTypes = {
  world: PropTypes.object.isRequired,
  onBusyChange: PropTypes.func,
  onOtherWorld: PropTypes.func,
};

function Line({ label, value }) {
  return (
    <Stack direction="row" spacing={2}>
      <Typography
        sx={{ ...T12, color: "text.secondary", width: 96, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Typography sx={{ ...T12, fontWeight: 600, color: "text.primary" }}>
        {value}
      </Typography>
    </Stack>
  );
}
Line.propTypes = { label: PropTypes.string, value: PropTypes.node };

/*
  Customize — a private copy of the ready world with the person's change
  (env-world-customize). The builder starts from this world's records, tools and rules and
  adds the change; its design opens at once and nothing is sealed until it's approved. No agent
  is needed: the copy is the organization's own ready environment, listed as Private and used
  with any agent once it's saved.
*/
function CustomizeTab({ world }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { canEdit } = useSimulationAccess();
  const isLockedBenchmark = Boolean(world.benchmarkRelease?.isLocked);
  const displayWorldName =
    (isLockedBenchmark && world.benchmarkRelease?.benchmarkName) || world.name;
  const [change, setChange] = useState("");
  const sources = useBuildSources();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  // Retry an unchanged request; edits to the text or sources start a new request.
  const submission = useRef(null);
  const ready =
    canEdit &&
    Boolean(change.trim() || sources.selection) &&
    !sources.blocked &&
    !submitting;
  const why =
    canEdit && !change.trim() && !sources.selection
      ? "Describe a change or attach your policies."
      : "";
  const build = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const payload = {
        suite_id: world.suite.id,
        name: `${displayWorldName} copy`,
        change: change.trim(),
        ...(sources.selection ? { source_selection: sources.selection } : {}),
      };
      const signature = JSON.stringify(payload);
      if (submission.current?.signature !== signature) {
        submission.current = { signature, key: harnessIdempotencyKey() };
      }
      const created = await createHarnessCustomization({
        ...payload,
        idempotency_key: submission.current.key,
      });
      queryClient.invalidateQueries({ queryKey: ["harness-jobs"] });
      startTransition(() =>
        navigate(
          paths.dashboard.simulate.environments.detail(created.job.job_id),
        ),
      );
    } catch (requestError) {
      if (requestError?.error === "idempotency_conflict")
        submission.current = null;
      setError(errorMessage(requestError));
      setSubmitting(false);
    }
  };
  return (
    <StartCard
      title={isLockedBenchmark ? "Copy to edit" : "Customize a private copy"}
      subtitle="Your own editable copy. Its scores won't compare with this release."
    >
      <Stack sx={{ p: 2 }} spacing={1.5}>
        {(world.lock || isLockedBenchmark) && (
          <Alert severity="info">
            {isLockedBenchmark
              ? "Creates an editable private copy without modifying the locked benchmark. Scores on the copy are separate from the locked benchmark baseline."
              : "You will create an unlocked private copy. The locked source stays unchanged; validate and lock the resulting environment separately for a new comparison baseline."}
          </Alert>
        )}
        <TextField
          multiline
          minRows={3}
          fullWidth
          size="small"
          value={change}
          disabled={submitting}
          onChange={(e) => setChange(e.target.value)}
          placeholder={`What should change in ${displayWorldName}? For example: refunds over $500 need a supervisor.`}
          inputProps={{ "aria-label": "What should change", maxLength: 4000 }}
          sx={INPUT_SX}
        />
        <BuildSourceFields
          sources={sources}
          disabled={submitting || !canEdit}
        />
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          You approve the design before it builds, then use the copy with any
          agent. Attached sources are reviewed first, including how personal
          data is handled.
        </Typography>
        {error && <Alert severity="error">{error}</Alert>}
      </Stack>
      <Stack direction="row" alignItems="center" spacing={1.5} sx={footSx}>
        <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!ready}
            onClick={build}
            startIcon={
              <Iconify icon="solar:pen-new-square-linear" width={14} />
            }
            sx={BTN_SX}
          >
            {submitting ? "Starting…" : "Build my copy"}
          </Button>
        </ViewerLock>
        {why && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {why}
          </Typography>
        )}
      </Stack>
    </StartCard>
  );
}
CustomizeTab.propTypes = { world: PropTypes.object.isRequired };

/**
 * A ready environment, opened from its card: World, Use with my agent and Customize.
 * Published locks expose verified splits; RL endpoints are a separate capability.
 */
export default function ReadyEnvironmentPanel({
  item,
  onBusyChange,
  onOtherWorld,
}) {
  const { world } = item;
  const isLockedBenchmark = Boolean(world.benchmarkRelease?.isLocked);
  const [params] = useSearchParams();
  const connecting = Boolean(params.get(READY_CONNECT_PARAM));
  const [tab, setTab] = useState(
    connecting ? "start" : item.initialTab || "world",
  );
  const activeTab = connecting ? "start" : tab;
  const [busy, setBusy] = useState(false);
  // A tab stays mounted once opened, so what was typed or picked there is still
  // there on the way back.
  const [opened, setOpened] = useState(() => new Set([tab]));
  const show = (next) => {
    setTab(next);
    setOpened((prev) => (prev.has(next) ? prev : new Set(prev).add(next)));
  };
  const ids = (id) => ({ tab: `ready-tab-${id}`, panel: `ready-panel-${id}` });
  const tabProps = (id) => ({
    value: id,
    id: ids(id).tab,
    "aria-controls": ids(id).panel,
    disabled: busy || connecting,
  });
  const panel = (id, node) =>
    (opened.has(id) || activeTab === id) && (
      <Box
        role="tabpanel"
        id={ids(id).panel}
        aria-labelledby={ids(id).tab}
        hidden={activeTab !== id}
      >
        {node}
      </Box>
    );
  const busyChanged = useCallback(
    (next) => {
      setBusy(next);
      onBusyChange?.(next);
    },
    [onBusyChange],
  );
  return (
    <Stack spacing={2} sx={{ pb: 2.5 }}>
      <Tabs value={activeTab} onChange={(_, v) => show(v)}>
        <Tab label="World" {...tabProps("world")} />
        <Tab label="Use with my agent" {...tabProps("start")} />
        <Tab
          label={isLockedBenchmark ? "Copy to edit" : "Customize"}
          {...tabProps("customize")}
        />
      </Tabs>
      {panel("world", <WorldTab world={world} onUse={() => show("start")} />)}
      {panel(
        "start",
        <UseTab
          world={world}
          onBusyChange={busyChanged}
          onOtherWorld={onOtherWorld}
        />,
      )}
      {panel("customize", <CustomizeTab world={world} />)}
    </Stack>
  );
}
ReadyEnvironmentPanel.propTypes = {
  item: PropTypes.object.isRequired,
  onBusyChange: PropTypes.func,
  // Back to the ready environments, to pick another.
  onOtherWorld: PropTypes.func,
};
