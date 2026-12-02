import PropTypes from "prop-types";
import { useEffect, useState, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import { useSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { runPlanHref } from "../_mock/runPlanLink";
import { membersOf } from "../_mock/improvementPolicy";
import { useConnectedAgents, useSimStore } from "../store";
import AgentSyncDialog from "../components/AgentSyncDialog";
import AgentRuntimeEditor from "../agents/AgentRuntimeEditor";
import SwitchVersionDialog from "../agents/SwitchVersionDialog";
import {
  agentIdOf,
  agentNameOf,
  agentNeedsRuntime,
  agentSourceOf,
  envAgentKey,
} from "../_mock/agentRegistry";
import {
  agentVersions,
  currentAgentVersion,
  currentEnvVersion,
  isAgentPinned,
  isCredentialsVersion,
  isPendingDraft,
  versionNumber,
} from "../_mock/versions";
import { envLabelOf } from "../_mock/envVersionKinds";
import { envVersionNameOf } from "../_mock/codeRefs";
import { replicationOf } from "../_mock/replication";
import { agentToolsFor, worldToolsFor } from "../_mock/toolFit";
import {
  applyAgentSwitch,
  firstAgentReadPlan,
  fitsEnvChannel,
} from "../_mock/agentSwitch";
import { channelLabel } from "../_mock/nudgeEffects";
import { scenarioStepOf, versionCardOf } from "../_mock/versionCard";
import AgentVersionCard, { ScenarioStepCard } from "./AgentVersionCard";
import NudgeCard from "./NudgeCard";
import ChangeAgentDrawer from "./agents/ChangeAgentDrawer";
import ConnectNewAgentDrawer from "./agents/ConnectNewAgentDrawer";
import { COMPAT_STATUS, compatibilityOf } from "../_mock/compatibility";
import { StatusDot } from "../components/primitives";
import { checksConnection } from "../_mock/connectionCheck";
import { isBuildStopped } from "../_mock/buildStop";
import {
  observabilityOnPatch,
  observeProjectOf,
  pendingProjectOf,
} from "../agents/observeProject";
import { PROVIDER_LABELS, sourceKindOf } from "../_mock/agentRegistry";
import AgentProjectNote from "../agents/AgentProjectNote";

const outlined = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/**
 * The agent this environment tests, in one line on Overview.
 *
 * The agent lives in Agents (RSI PRD: Agents is "the one list"), so this
 * says only what belongs to the pairing — which agent, the version tested
 * here, where it runs and what a run proves — and offers the one decision
 * that is this environment's: switch to the version in production when it's
 * ahead. View agent opens the agent on its Environments tab, with this
 * environment picked out and a way back. The menu holds Sync agent — a new
 * version of the same agent. An environment never points at a different
 * agent: one that moved platform or was rebuilt under a new ID is moved on
 * its own page (Connection → Move…) and stays the same agent; a different
 * agent builds its own environment. Picking an agent here is only for one
 * that has none yet (a template's placeholder, or nothing connected).
 *
 * `openPick` (a counter) opens the agent picker from elsewhere on the page —
 * "Connect agent" on an environment that has none.
 */
export default function EnvAgentLine({
  env,
  envState,
  patch,
  locked = false,
  onFork,
  openPick = 0,
}) {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const { agents, state, recordAgentVersion, changeEnvAgent } =
    useConnectedAgents();
  const { dispatch: storeDispatch } = useSimStore();
  const agent = envState?.agent || null;
  const placeholder = !!agent?.seeded;
  const key = agent ? envAgentKey(agent, env?.id) : null;
  const record = agents.find((a) => a.key === key) || null;
  const name =
    record?.name || agent?.name || agentNameOf(agent) || "the connected agent";

  const versions = agentVersions(envState);
  const active =
    currentAgentVersion(envState)?.label ||
    versions[versions.length - 1]?.label ||
    "v1";
  /* The environment's default version: production (moves with every
     released version) unless someone set another. */
  const pinned = isAgentPinned(envState);
  const production = record?.production || null;
  const behind = pinned && !!production && production !== active;
  /* A newer version that isn't in production yet — a synced change or a fix
     shipped as a draft. Said quietly; a released one can be tried here, a
     draft can't — a draft is never what an environment tests. */
  const newest = record?.latest || null;
  const newer =
    !behind && !!newest && versionNumber(newest) > versionNumber(active)
      ? newest
      : null;
  const newerIsDraft =
    !!newer && (!!record?.latestIsDraft || isPendingDraft(envState, newer));
  const switchTo = behind ? production : newerIsDraft ? null : newer;
  /* Through the store, against the newest state — a version saved a moment
     ago (Sync) is already production when this runs. */
  const testHere = (label) =>
    patch && storeDispatch({ type: "pinAgentVersion", envId: env.id, label });
  /* A code agent's version reads as its commit — "main @ 3f9a2c1". */
  const nm = (l) => envVersionNameOf(envState, l, env?.id).main;

  const [menu, setMenu] = useState(null);
  const [switching, setSwitching] = useState(false);
  /* A new default for a pairing no check has covered waits for its check;
     the environment keeps testing the old version until it passes. A
     credentials-only version behaves as its base, so it moves at once.
     ?check=fail on the page makes the check fail. */
  const checkable = checksConnection(record || agent);
  const needsCheck = (label) =>
    checkable && !isCredentialsVersion(versions.find((x) => x.label === label));
  const [pendingDefault, setPendingDefault] = useState(null);
  const [failedDefault, setFailedDefault] = useState(null);
  const makeDefault = (label) => {
    setFailedDefault(null);
    if (!needsCheck(label)) return testHere(label);
    setPendingDefault(label);
    setTimeout(() => {
      setPendingDefault(null);
      if (new URLSearchParams(window.location.search).get("check") === "fail") {
        setFailedDefault({
          label,
          reason: "it didn't reply to the test message",
        });
        enqueueSnackbar(
          `${nm(label)} didn't pass its check here — the default stays ${nm(active)}.`,
          { variant: "error" },
        );
        return;
      }
      testHere(label);
      enqueueSnackbar(
        `${nm(label)} passed its check here — it's now the default.`,
        { variant: "success" },
      );
    }, 6000);
  };
  const [syncOpen, setSyncOpen] = useState(false);
  const [changing, setChanging] = useState(false);
  const [connectingNew, setConnectingNew] = useState(false);
  /* Only an environment without a real agent picks one. */
  useEffect(() => {
    if (openPick && !locked && (!agent || placeholder)) setChanging(true);
  }, [openPick, locked]); // eslint-disable-line react-hooks/exhaustive-deps

  /* Connecting here only ever gives an environment its first real agent
     (none yet, or a template's placeholder). That agent arrives with its own
     versions — it is not the next version of the placeholder, so placeholder
     runs never read as an earlier version of it. */
  const choose = ({
    agent: next,
    versions: vs,
    activeLabel,
    name: n,
    picked,
  }) => {
    const candidate = picked || { ...next, name: n, versions: vs, usedIn: [] };
    /* Connected just now from "Connect a new agent" but it's another type:
       it's in Agents, and this environment keeps the agent it has. */
    if (!fitsEnvChannel(candidate, env, state)) {
      setChanging(false);
      setConnectingNew(false);
      enqueueSnackbar(
        `${n} is connected, but it isn't a ${channelLabel(env?.surface).toLowerCase()} agent — build an environment for it from Environments. This one keeps ${placeholder ? "its placeholder" : "no agent for now"}.`,
        { variant: "info" },
      );
      return;
    }
    /* Built from a description, the world has no tools yet: read them from the agent now. */
    const read = firstAgentReadPlan(env, envState, {
      picked: candidate,
      label: activeLabel,
      agentName: n,
      state,
    });
    applyAgentSwitch({
      env,
      envState,
      plan: null,
      agent: next,
      versions: vs,
      activeLabel,
      changeEnvAgent,
      patch,
    });
    if (read) {
      storeDispatch({
        type: "patchEnvironment",
        envId: env.id,
        patch: read.envPatch,
      });
      patch(read.statePatch);
    }
    setChanging(false);
    setConnectingNew(false);
    const live = (envState?.scenarios || []).filter(
      (r) => !r.retired && !r.archived,
    ).length;
    const viaMcp = read
      ? read.tools.filter(
          (t) =>
            t.via?.kind === "mcp" &&
            !read.fromAgent.some((a) => a.name === t.name),
        ).length
      : 0;
    enqueueSnackbar(
      read
        ? `This environment now tests ${n}${activeLabel ? ` ${activeLabel}` : ""} — its ${read.fromAgent.length} tool${read.fromAgent.length === 1 ? "" : "s"} were read into the world${viaMcp ? `, beside the ${viaMcp} added from MCP` : ""}${live ? `, and ${live} scenario${live === 1 ? "" : "s"} need re-checking` : ""}${read.savedEdits ? `. Your ${read.savedEdits} unsaved edit${read.savedEdits === 1 ? " was" : "s were"} saved with it` : ""}`
        : `This environment now tests ${n}${activeLabel ? ` ${activeLabel}` : ""} — the world and scenarios apply as they are`,
      { variant: "success" },
    );
  };
  /* The agent, on its Environments tab, with this environment picked out. */
  /* Can this agent run this world — the compatibility summary, one line. */
  const compat = useMemo(
    () =>
      agent && !placeholder
        ? compatibilityOf({
            env,
            envState,
            agent: {
              ...agent,
              values: { ...(agent.values || {}), ...(record?.values || {}) },
            },
          })
        : null,
    [agent, placeholder, env, envState, record],
  );
  /* Readiness lives in Run setup (plan T06): this opens it. */
  const viewCompat = () => navigate(runPlanHref(env.id));
  const viewAgent = () =>
    navigate(
      `${paths.dashboard.agents}/connected/${agentIdOf(key)}?tab=environments&env=${encodeURIComponent(env.id)}`,
      { state: { from: "environment", envId: env.id, envName: env.name } },
    );

  const drawers = (
    <>
      <ChangeAgentDrawer
        open={changing}
        onClose={() => setChanging(false)}
        env={env}
        currentKey={key}
        onChoose={choose}
        onConnectNew={() => {
          setChanging(false);
          setConnectingNew(true);
        }}
      />
      <ConnectNewAgentDrawer
        open={connectingNew}
        onClose={() => setConnectingNew(false)}
        onConnected={choose}
        channel={env?.surface || null}
      />
    </>
  );

  /* No agent: Overview's own "Connect your agent" banner says so; only the picker lives here. */
  if (!agent) return drawers;

  if (placeholder) {
    return (
      <>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            my: 2,
            px: 2,
            py: 1.25,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
          }}
        >
          <Iconify
            icon="solar:cpu-bolt-linear"
            width={16}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            sx={{
              typography: "s2",
              flex: 1,
              minWidth: 0,
              color: "text.secondary",
            }}
          >
            {locked
              ? "Tests the placeholder this template ships with. Fork the environment to test your own agent."
              : `Tests ${agent.name || "a template placeholder"} until you connect your agent.`}
          </Typography>
          {locked ? (
            onFork && (
              <Button
                size="small"
                variant="outlined"
                onClick={onFork}
                sx={outlined}
              >
                Fork environment
              </Button>
            )
          ) : (
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => setChanging(true)}
              sx={{ flexShrink: 0 }}
            >
              Connect your agent
            </Button>
          )}
        </Stack>
        {drawers}
      </>
    );
  }

  const source = agentSourceOf(agent);
  const rep = replicationOf(agent, env);
  const card = versionCardOf(envState);
  const step = scenarioStepOf(envState);
  /* The agent's change, said where the agent is — the same rows as Needs
     input (AgentVersionCard), so it reads and is answered the same way. */
  const changePatch = locked ? null : patch;
  const showCard = card?.status === "open";
  const showStep = step?.status === "open";
  return (
    <Box
      sx={{
        my: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 2, py: 1.25 }}
      >
        <Iconify
          icon={source.icon || "solar:cpu-bolt-linear"}
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography noWrap sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
          <Box component="span" sx={{ color: "text.tertiary" }}>
            Tests{" "}
          </Box>
          <Box
            component="span"
            sx={{ fontWeight: 600 }}
          >{`${name} ${nm(active)}`}</Box>
          <Box
            component="span"
            sx={{ color: "text.tertiary" }}
          >{` · ${source.label} · ${rep.proofLabel}`}</Box>
          <Box component="span" sx={{ color: "text.tertiary" }}>
            {pinned ? ` · default ${nm(active)}` : " · default: production"}
          </Box>
          {behind && !pendingDefault && (
            <Box
              component="span"
              sx={{ color: "text.secondary" }}
            >{` · ${nm(production)} is in production`}</Box>
          )}
          {newer && (
            <Box component="span" sx={{ color: "text.secondary" }}>
              {newerIsDraft
                ? ` · ${nm(newer)} is a draft, tested here once released`
                : ` · ${nm(newer)} is newer`}
            </Box>
          )}
        </Typography>
        {pendingDefault && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ flexShrink: 0 }}
          >
            <StatusDot status="running" size={6} live />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {`Checking ${pendingDefault} before it becomes the default`}
            </Typography>
          </Stack>
        )}
        {switchTo && !locked && !pendingDefault && !failedDefault && (
          <Button
            size="small"
            variant="outlined"
            onClick={() => setSwitching(true)}
            sx={outlined}
          >
            {behind ? "Default to production" : `Try ${nm(switchTo)}`}
          </Button>
        )}
        <Button
          variant="outlined"
          size="small"
          onClick={viewAgent}
          endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
          sx={{ color: "text.primary", flexShrink: 0 }}
        >
          View agent
        </Button>
        {!locked && source.syncable && (
          <IconButton
            size="small"
            aria-label="More agent actions"
            onClick={(e) => setMenu(e.currentTarget)}
          >
            <Iconify icon="solar:menu-dots-linear" width={20} />
          </IconButton>
        )}
      </Stack>
      {/* A multi-agent agent's participants (30 Nov): the run plan names
          them, so the environment shows who they are, under the agent. */}
      <ParticipantsRow agent={record || agent} env={env} />
      {/* The agent's tracing project — the same one its real calls land in,
          so this environment, the agent and its traces read as one. */}
      {record && (
        <ProjectRow agent={record} state={state} agents={agents} env={env} />
      )}
      {/* A default whose check failed stays where it was; said on its own row. */}
      {failedDefault && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2,
            py: 0.75,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <StatusDot status="failed" size={6} live={false} />
          <Typography
            noWrap
            sx={{
              typography: "s2",
              color: "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {`${nm(failedDefault.label)} didn't pass its check here: ${failedDefault.reason}. The default stays ${nm(active)}.`}
          </Typography>
          <Button
            variant="outlined"
            size="small"
            onClick={() => makeDefault(failedDefault.label)}
            sx={{ color: "text.primary", flexShrink: 0 }}
          >
            Check again
          </Button>
        </Stack>
      )}
      {/* Ready to run means something exists to run — not while the agent is
          still being read, the design waits for approval, or a first build
          stopped before it finished. */}
      {compat &&
        !["building", "awaiting_approval"].includes(env?.buildStatus) &&
        !isBuildStopped(envState?.versionBuild) && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2,
              py: 0.75,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <StatusDot
              status={COMPAT_STATUS[compat.worst].dot}
              size={6}
              live={false}
            />
            <Typography
              noWrap
              sx={{
                typography: "s2",
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {/* "Ready" only for what can run: all blocked can't run at all,
                  some blocked runs the rest. */}
              {!compat.scope.blocked.length
                ? "Ready to run · no scenario blocked for this agent"
                : compat.scope.runnable > 0
                  ? `Ready to run ${compat.scope.runnable} of ${compat.scope.requested} scenarios · ${compat.scope.blocked.length} blocked for this agent`
                  : `Can't run with this agent · all ${compat.scope.requested} scenarios blocked`}
            </Typography>
            <Button
              variant="outlined"
              size="small"
              onClick={viewCompat}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
              sx={{ color: "text.primary", flexShrink: 0 }}
            >
              Review in Run setup
            </Button>
          </Stack>
        )}
      {agentNeedsRuntime(agent) && !locked && (
        <Box sx={{ px: 2, pb: 1.5 }}>
          <AgentRuntimeEditor agent={{ ...agent, key }} variant="embedded" />
        </Box>
      )}
      {/* The agent's change, said where the agent is — answered right here. */}
      {showCard && (
        <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
          <AgentVersionCard
            env={env}
            envState={envState}
            patch={changePatch}
            px={2}
            renderNudge={(n) => (
              <NudgeCard
                nudge={n}
                env={env}
                envState={envState}
                patch={changePatch}
              />
            )}
          />
        </Box>
      )}
      {showStep && (
        <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
          <ScenarioStepCard
            env={env}
            envState={envState}
            patch={changePatch}
            px={2}
          />
        </Box>
      )}

      <Menu
        anchorEl={menu}
        open={!!menu}
        onClose={() => setMenu(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {source.syncable && (
          <MenuItem
            onClick={() => {
              setMenu(null);
              setSyncOpen(true);
            }}
            sx={{ typography: "s2" }}
          >
            <Iconify
              icon="solar:refresh-linear"
              width={16}
              sx={{ mr: 1, color: "text.secondary" }}
            />
            Sync agent
          </MenuItem>
        )}
      </Menu>

      <SwitchVersionDialog
        open={switching}
        onClose={() => setSwitching(false)}
        env={env}
        envState={envState}
        label={switchTo || active}
        checks={needsCheck(switchTo || active)}
        onConfirm={() => {
          makeDefault(switchTo);
          setSwitching(false);
        }}
      />
      {source.syncable && (
        <AgentSyncDialog
          open={syncOpen}
          onClose={() => setSyncOpen(false)}
          agent={agent}
          versions={versions}
          env={env}
          baseTools={agentToolsFor(
            env,
            envState,
            versions[versions.length - 1]?.label,
          )}
          runningLabel={active}
          worldTools={worldToolsFor(env, envState).map((t) => t.name)}
          envVersionLabel={envLabelOf(
            env,
            envState,
            currentEnvVersion(env, envState)?.label,
          )}
          onSave={(v) => recordAgentVersion(key, v)}
          onRunHere={testHere}
        />
      )}
      {drawers}
    </Box>
  );
}

EnvAgentLine.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object,
  patch: PropTypes.func.isRequired,
  locked: PropTypes.bool,
  onFork: PropTypes.func,
  /* Bumped to open the agent picker — "Connect agent" elsewhere on the page. */
  openPick: PropTypes.number,
};

/* Where the tested agent's traces land, under the agent line. An agent with
   no project yet gets the same note the Build environment dialog shows. */
/* The coordinator and the workers it hands off to — the agent's own
   participants, never actors. One line, names in view; the full card
   (each worker's tools) is on the agent's Definition tab. */
function ParticipantsRow({ agent, env }) {
  const navigate = useNavigate();
  const members = membersOf(agent);
  if (members.length < 2) return null;
  const [coordinator, ...workers] = members;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      data-testid="env-agent-participants"
      sx={{ px: 2, py: 1, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Iconify
        icon="solar:users-group-rounded-linear"
        width={16}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Typography
        noWrap
        title={`${coordinator.name} (coordinator) → ${workers.map((w) => w.name).join(", ")}`}
        sx={{ typography: "s2", flex: 1, minWidth: 0 }}
      >
        <Box component="span" sx={{ color: "text.tertiary" }}>
          Participants{" "}
        </Box>
        <Box component="span" sx={{ fontWeight: 600 }}>
          {coordinator.name}
        </Box>
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {" (coordinator) → "}
        </Box>
        <Box component="span">{workers.map((w) => w.name).join(", ")}</Box>
      </Typography>
      <Button
        size="small"
        variant="outlined"
        onClick={() =>
          navigate(
            `${paths.dashboard.agents}/connected/${agentIdOf(agent.key)}?tab=definition&focus=participants`,
            {
              state: { from: "environment", envId: env.id, envName: env.name },
            },
          )
        }
        endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
        sx={{ color: "text.primary", flexShrink: 0 }}
      >
        View on agent
      </Button>
    </Stack>
  );
}
ParticipantsRow.propTypes = {
  agent: PropTypes.object,
  env: PropTypes.object,
};

function ProjectRow({ agent, state, agents, env }) {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const { setAgentValues } = useConnectedAgents();
  const project = observeProjectOf(agent, state, agents);
  if (!project)
    return (
      <Box sx={{ px: 2, pb: 1.25 }}>
        <AgentProjectNote agent={agent} />
      </Box>
    );
  const v = agent.values || {};
  const hosted = sourceKindOf(agent) === "platform";
  const provider = PROVIDER_LABELS[v.provider] || "its platform";
  /* A hosted agent's calls are pulled with its key: off until observability is on. */
  const notPulled = hosted && !v.observability?.on;
  const waiting = !hosted && !!pendingProjectOf(agent, state, agents);
  const flowing = !notPulled && !waiting;
  /* No real calls yet: say what this environment runs on, with the one step that changes it. */
  const note = notPulled
    ? ` · ${provider} calls aren't pulled in yet, so scenarios come from the agent only`
    : waiting
      ? " · no real calls yet, so scenarios come from the agent only"
      : " · real calls come in here";
  const action = notPulled
    ? {
        label: "Turn on observability",
        onClick: () => {
          setAgentValues(
            agent.key,
            observabilityOnPatch(agent, project.project),
          );
          enqueueSnackbar(
            `Observability on — ${provider} calls are pulled into ${project.name}.`,
            { variant: "success" },
          );
        },
      }
    : waiting
      ? {
          label: "Set up tracing",
          onClick: () =>
            navigate(
              `${paths.dashboard.agents}/connected/${agentIdOf(agent.key)}?tab=overview&tracing=setup`,
            ),
        }
      : {
          /* Real calls are in: the next step is turning their failures into tests. */
          label: "Add real failures",
          onClick: () =>
            navigate(
              `${paths.dashboard.simulate.environmentDetail(env.id)}/scenarios?add=observe`,
            ),
        };
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      data-testid="env-agent-project"
      sx={{ px: 2, py: 1, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Iconify
        icon="solar:graph-new-linear"
        width={16}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Typography noWrap sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
        <Box component="span" sx={{ color: "text.tertiary" }}>
          Traces in{" "}
        </Box>
        <Box component="span" sx={{ fontWeight: 600 }}>
          {project.name}
        </Box>
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {note}
        </Box>
      </Typography>
      <Button
        size="small"
        variant={flowing ? "outlined" : "contained"}
        color="primary"
        onClick={action.onClick}
        sx={{ flexShrink: 0, ...(flowing && outlined) }}
      >
        {action.label}
      </Button>
    </Stack>
  );
}
ProjectRow.propTypes = {
  env: PropTypes.object,
  agent: PropTypes.object,
  state: PropTypes.object,
  agents: PropTypes.array,
};
