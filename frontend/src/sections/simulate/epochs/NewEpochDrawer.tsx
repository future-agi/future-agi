import { useEffect, useMemo, useState } from "react";
import {
  useInfiniteQuery,
  useIsFetching,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  Autocomplete,
  Box,
  Button,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { useDebounce } from "src/hooks/use-debounce";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import {
  FIX_LIVE_STATES,
  fixLaunchOptionsKey,
  useEnvironmentFixRuns,
  useFixLaunchOptions,
} from "src/api/simulate-environments/fixRuns";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import { listRunTestExecutions } from "src/api/simulate-environments/runs";
import useConnectAgentPath from "src/sections/agent-playground/useConnectAgentPath";
import BuildEnvironmentDialog from "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog";
import { pickerReasonFor } from "src/sections/agent-playground/connected/detail/agentEpochsHelpers";
import {
  modalityLabel,
  sourceLabel,
} from "src/sections/agent-playground/connected/connectedAgentLabels";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import { MODALITY } from "src/sections/simulate/environments/agentTypes";
import {
  LaunchFixSetup,
  RunEpochButton,
} from "src/sections/simulate/environments/workspace/improvements/LaunchFixDialog";
import { fixName } from "src/sections/simulate/environments/workspace/improvements/fixRunView";

import { isExternalAgentSource } from "./epochGroups";

// The picker shows one page of the search's matches; typing finds any agent.
const AGENT_OPTIONS = 25;
// The environments list's largest page; an agent's environments are read to the end.
const ENVIRONMENTS_PAGE = 100;
const LIVE_STATES = [...FIX_LIVE_STATES];
const UNFINISHED_RUN_STATUSES = new Set([
  "pending",
  "running",
  "evaluating",
  "cancelling",
]);
const FINISHED_RUN_STATUSES = new Set(["completed", "failed", "cancelled"]);
const TITLE = "New epoch";

// One line either way, so the agent field below never moves.
const SUBTITLE =
  "Pick the agent to improve. It runs in that agent's main environment.";
// What it searches for, once there is a setup to start; until then, the ask.
const subtitleFor = (
  agent: AgentChoice | null,
  ready: boolean,
  locked: boolean,
  notEditable: boolean,
) => {
  if (agent && ready) {
    return `Searches for a better ${agent.name}, scored by this environment.`;
  }
  if (locked && agent) {
    return notEditable
      ? `Epoch can't change ${agent.name} yet.`
      : `Runs in ${agent.name}'s main environment.`;
  }
  return SUBTITLE;
};

export interface AgentChoice {
  id: string;
  name: string;
  modality: string | null;
  direction: string | null;
  source: string | null;
  environmentCount: number;
}

interface AgentEnvironment {
  id: string;
  name: string;
  // The list's lifecycle: building, running, completed (built), failed, awaiting approval.
  status: string;
  epoch_pickable: boolean;
  created_at: string;
  last_run: {
    test_execution_id: string;
    run_test_id?: string | null;
    run_number: number | null;
    status?: string | null;
  } | null;
}

interface EnvironmentsPage {
  next: string | null;
  results: AgentEnvironment[];
}

interface RunningEpoch {
  id: string;
  number: number | null;
}

// Epoch starts from a run, so an environment can start one once it has run.
const hasRun = (env: AgentEnvironment) => !!env.last_run;
// Built: its build finished. One that failed or is still building can't run yet.
const isBuilt = (env: AgentEnvironment) => env.status === "completed";

// Every environment of the agent, the first built first: that one is its main
// environment. The list answers newest first, so it is read to the last page.
function useAgentEnvironments(agentId: string | null) {
  const query = useInfiniteQuery({
    queryKey: ["epochs-page", "agent-environments", agentId],
    queryFn: ({ pageParam }) =>
      listHarnessEnvironments({
        page: pageParam,
        limit: ENVIRONMENTS_PAGE,
        agentDefinitionId: agentId,
      }) as Promise<EnvironmentsPage>,
    initialPageParam: 1,
    getNextPageParam: (last: EnvironmentsPage, pages: EnvironmentsPage[]) =>
      last?.next ? pages.length + 1 : undefined,
    enabled: !!agentId,
  });
  const {
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  } = query;
  // A page that failed stops the reading: the drawer says so, never retries in a loop.
  const more = !!hasNextPage && !isFetchNextPageError;
  useEffect(() => {
    if (more && !isFetchingNextPage) fetchNextPage();
  }, [more, isFetchingNextPage, fetchNextPage]);
  const environments = useMemo(
    () =>
      (query.data?.pages ?? [])
        .flatMap((page) => page.results ?? [])
        .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at)),
    [query.data],
  );
  return {
    environments,
    loading: !!agentId && (query.isLoading || more),
    failed: !!query.error || isFetchNextPageError,
  };
}

function Steps({ title, steps }: { title: string; steps: string[] }) {
  return (
    <Box>
      <Typography sx={{ typography: "m3", mb: 1 }}>{title}</Typography>
      <Stack spacing={1} component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {steps.map((step, i) => (
          <Stack key={step} component="li" direction="row" spacing={1.25}>
            <Typography
              sx={{
                typography: "s1",
                color: "text.tertiary",
                width: 12,
                flexShrink: 0,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {i + 1}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {step}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

const HOW_AN_EPOCH_RUNS = [
  "Starts from the newest run in the agent's main environment, to see what fails.",
  "Tries changes within the credit and time limits you set for the whole epoch.",
  "Proves the best on held-back and must-pass scenarios.",
];

const WHAT_HAPPENS_NEXT = [
  "Build its environment from what we read: simulated tools, seeded data, rules and scenarios. A few minutes.",
  "Run it once, to see where it fails.",
  "Run an epoch on what that run finds, proven on held-back scenarios.",
];

const plural = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;

// "Voice · Vapi": the agent's type and where it lives, when known.
const agentFacts = (agent: AgentChoice): string[] =>
  [
    modalityLabel(agent),
    agent.source ? sourceLabel(agent.source) : null,
  ].filter((part): part is string => !!part && part !== "—");

// A picker row's second line: its facts and how many environments test it.
const agentLine = (agent: AgentChoice) =>
  [
    ...agentFacts(agent),
    agent.environmentCount
      ? plural(agent.environmentCount, "environment")
      : "No environment yet",
  ].join(" · ");

// A picker row's second line: one Epoch can't change says why instead.
const optionLine = (agent: AgentChoice) => {
  const reason = pickerReasonFor(agent);
  return reason ? [...agentFacts(agent), reason].join(" · ") : agentLine(agent);
};

// The type's icon as My environments shows it (voice, chat).
function AgentIcon({ agent }: { agent: AgentChoice }) {
  const icon = agent.modality
    ? (MODALITY as Record<string, { icon: string } | undefined>)[agent.modality]
        ?.icon
    : undefined;
  return icon ? (
    <Iconify
      icon={icon}
      width={14}
      sx={{ color: "text.tertiary", flexShrink: 0, mt: 0.25 }}
    />
  ) : (
    <Box sx={{ width: 16, flexShrink: 0 }} />
  );
}

// Any agent, found by a server-side search: one with no environment yet too.
function AgentPicker({
  value,
  onChange,
}: {
  value: AgentChoice | null;
  onChange: (agent: AgentChoice | null) => void;
}) {
  const [search, setSearch] = useState("");
  const query = useDebounce(search, 300);
  const { data, isFetching } = useConnectedAgents({
    page: 0,
    pageSize: AGENT_OPTIONS,
    search: query,
    filters: {},
  });
  const items = (data?.items ?? []) as AgentChoice[];
  // The picked agent stays an option after the search clears, even when it isn't
  // on the first page of every agent.
  const options =
    value && !items.some((one) => one.id === value.id)
      ? [value, ...items]
      : items;
  return (
    <Autocomplete<AgentChoice>
      size="small"
      fullWidth
      value={value}
      options={options}
      loading={isFetching}
      // The server already matched the search.
      filterOptions={(list) => list}
      isOptionEqualToValue={(a, b) => a.id === b.id}
      // Shown but not pickable: an epoch can't change an agent outside Future AGI.
      getOptionDisabled={(agent) => !!pickerReasonFor(agent)}
      getOptionLabel={(agent) => agent.name}
      onChange={(_e, agent) => onChange(agent)}
      onInputChange={(_e, text, reason) => {
        if (reason === "input") setSearch(text);
        if (reason === "clear" || reason === "reset") setSearch("");
      }}
      noOptionsText={
        query
          ? "No agent matches"
          : "No agents connected yet. Connect one from Agents first."
      }
      renderOption={(props, agent) => (
        <Box component="li" {...props} key={agent.id}>
          <Stack direction="row" spacing={1} alignItems="flex-start">
            <AgentIcon agent={agent} />
            <Box minWidth={0}>
              <Typography sx={{ typography: "s1" }}>{agent.name}</Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {optionLine(agent)}
              </Typography>
            </Box>
          </Stack>
        </Box>
      )}
      renderInput={(params) => (
        <TextField
          {...params}
          placeholder="Choose an agent"
          inputProps={{ ...params.inputProps, "aria-label": "Agent" }}
        />
      )}
    />
  );
}

function Note({
  children,
  testId,
}: {
  children: React.ReactNode;
  testId: string;
}) {
  // A status a screen reader announces as it changes, from loading to the reason.
  return (
    <Typography
      role="status"
      aria-live="polite"
      sx={{ typography: "s1", color: "text.secondary" }}
      data-testid={testId}
    >
      {children}
    </Typography>
  );
}

// The Epochs page's New epoch (and an agent's Epochs tab, with `agent` preset):
// pick the agent (or lock to the preset one), and the same Run Epoch setup a
// run's Debug failures opens appears under it, in its main environment. An
// agent with no environment builds one first; one already improving there
// opens that epoch instead of starting a second.
export default function NewEpochDrawer({
  open,
  onClose,
  backTo,
  agent: presetAgent = null,
}: {
  open: boolean;
  onClose: () => void;
  backTo?: string;
  agent?: AgentChoice | null;
}) {
  const navigate = useNavigate();
  const connectPath = useConnectAgentPath();
  const [pickedAgent, setPickedAgent] = useState<AgentChoice | null>(null);
  const agent = presetAgent ?? pickedAgent;
  const lockedAgent = !!presetAgent;
  const [picked, setPicked] = useState("");
  const [building, setBuilding] = useState(false);
  useEffect(() => {
    setPicked("");
  }, [presetAgent?.id]);
  const withEnvironments = !!agent && agent.environmentCount > 0;
  const {
    environments: all,
    loading,
    failed,
  } = useAgentEnvironments(withEnvironments ? agent.id : null);
  const pickable = all.filter((env) => env.epoch_pickable);
  // The main environment: the first one built (else the first made), unless the
  // person picks another.
  const environment =
    pickable.find((env) => env.id === picked) ??
    pickable.find(isBuilt) ??
    pickable[0];
  const lastRun = environment?.last_run ?? null;
  const lastRunStatus = String(lastRun?.status ?? "").toLowerCase();
  const lastRunNeedsFallback = Boolean(
    lastRun && UNFINISHED_RUN_STATUSES.has(lastRunStatus),
  );
  const runTestId = lastRun?.run_test_id ?? null;
  const fallbackRunsQuery = useQuery({
    queryKey: ["epochs-page", "fallback-finished-run", runTestId],
    queryFn: () =>
      listRunTestExecutions(runTestId, { page: 1, limit: 20, summary: true }),
    enabled:
      open && lastRunNeedsFallback && Boolean(runTestId) && !loading && !failed,
  });
  const finishedFallbackRun = useMemo(() => {
    const raw = fallbackRunsQuery.data;
    const results = Array.isArray(raw?.results)
      ? raw.results
      : Array.isArray(raw)
        ? raw
        : [];
    return (
      results.find(
        (item: { id?: string; status?: string }) =>
          item?.id &&
          FINISHED_RUN_STATUSES.has(String(item.status ?? "").toLowerCase()),
      ) ?? null
    );
  }, [fallbackRunsQuery.data]);
  const resolvingFallbackRun =
    lastRunNeedsFallback && Boolean(runTestId) && fallbackRunsQuery.isLoading;
  const sourceRunId = lastRunNeedsFallback
    ? (finishedFallbackRun?.id ?? lastRun?.test_execution_id)
    : lastRun?.test_execution_id;
  // Read once every page is in, so it is the main environment's run, not a newer one's.
  const { options, error: optionsError } = useFixLaunchOptions(sourceRunId, {
    enabled:
      open && !!sourceRunId && !loading && !failed && !resolvingFallbackRun,
  });
  // An epoch already runs there: the newest live one of the environment is it,
  // since only one runs at a time.
  const runningThere = options?.blocked?.code === "fix_run_active";
  const live = useEnvironmentFixRuns(runningThere ? environment?.id : null, {
    pageSize: 1,
    states: LIVE_STATES,
  });
  const running = (live.fixes[0] ?? null) as RunningEpoch | null;
  // It ended since the options were read: read them again, once, so it holds
  // nothing back. Still refused after that, the setup shows the server's reason.
  const ended = runningThere && !live.isLoading && !live.error && !running;
  const [reread, setReread] = useState<string | null>(null);
  const queryClient = useQueryClient();
  useEffect(() => {
    if (ended && sourceRunId && reread !== sourceRunId) {
      setReread(sourceRunId);
      queryClient.invalidateQueries({
        queryKey: fixLaunchOptionsKey(sourceRunId),
      });
    }
  }, [ended, sourceRunId, reread, queryClient]);
  // Waiting holds through that read too, so the blocked setup never flashes.
  const rereading =
    useIsFetching({
      queryKey: sourceRunId ? fixLaunchOptionsKey(sourceRunId) : ["none"],
    }) > 0;
  const findingRunning =
    runningThere &&
    !running &&
    (live.isLoading || (ended && (reread !== sourceRunId || rereading)));

  const go = (to: string) => {
    onClose();
    navigate(to, backTo ? { state: { backTo } } : undefined);
  };

  // "Voice · Upload · runs in Booking line · 2 more environments"
  const more = pickable.length - 1;
  // Without an environment Epoch can use, the agent's own facts.
  const helper = !agent
    ? null
    : environment
      ? [
          ...agentFacts(agent),
          `runs in ${environment.name}`,
          ...(more > 0 ? [`${plural(more, "more environment")}`] : []),
        ].join(" · ")
      : agentLine(agent);

  const lead = (
    <Stack spacing={2}>
      {lockedAgent && agent ? (
        <Box data-testid="new-epoch-preset-agent">
          <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.5 }}>
            Agent
          </Typography>
          <Stack direction="row" spacing={1} alignItems="flex-start">
            <AgentIcon agent={agent} />
            <Box minWidth={0}>
              <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                {agent.name}
              </Typography>
              {helper && (
                <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                  {helper}
                </Typography>
              )}
            </Box>
          </Stack>
        </Box>
      ) : (
        <Box>
          <Stack
            direction="row"
            alignItems="baseline"
            justifyContent="space-between"
            sx={{ mb: 0.75 }}
          >
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              Agent
            </Typography>
            {agent && (
              <Link
                component={RouterLink}
                href={connectPath}
                underline="hover"
                sx={{ typography: "s3", color: "text.secondary" }}
              >
                Connect a new agent
              </Link>
            )}
          </Stack>
          <AgentPicker
            value={agent}
            onChange={(next) => {
              setPickedAgent(next);
              setPicked("");
            }}
          />
          {agent ? (
            helper && (
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mt: 0.75 }}
              >
                {helper}
              </Typography>
            )
          ) : (
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.75 }}
            >
              Agent not connected yet?{" "}
              <Link component={RouterLink} href={connectPath} underline="hover">
                Connect it
              </Link>
            </Typography>
          )}
        </Box>
      )}
      {pickable.length > 1 && (
        <Box>
          <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}>
            Environment
          </Typography>
          <TextField
            select
            fullWidth
            size="small"
            value={environment?.id ?? ""}
            onChange={(e) => setPicked(e.target.value)}
            SelectProps={{
              SelectDisplayProps: { "aria-label": "Environment" },
            }}
          >
            {pickable.map((env) => (
              <MenuItem key={env.id} value={env.id} sx={{ typography: "s1" }}>
                {hasRun(env) ? env.name : `${env.name} · no run yet`}
              </MenuItem>
            ))}
          </TextField>
        </Box>
      )}
    </Stack>
  );

  // Counted but none listed (one still in review, say) reads as none yet.
  const noEnvironment =
    !!agent && (!withEnvironments || (!loading && !failed && !all.length));
  // External/hosted agents can't be changed by an epoch: reuse epoch_pickable
  // when environments exist, and fall back to source when none exist yet.
  const notEditable =
    !!agent &&
    !loading &&
    !failed &&
    ((all.length > 0 && !pickable.length) ||
      (noEnvironment && isExternalAgentSource(agent.source)));
  const settled = !resolvingFallbackRun && (!!options || !!optionsError);
  // The setup, once its run's options are read and nothing runs there.
  const ready =
    !!agent &&
    !!environment &&
    !!sourceRunId &&
    !loading &&
    !failed &&
    settled &&
    !running &&
    !findingRunning;

  // Until then, what stands in for it, and the one thing to do next.
  let body: React.ReactNode = (
    <Steps title="How an epoch runs" steps={HOW_AN_EPOCH_RUNS} />
  );
  let action: React.ReactNode = <RunEpochButton disabled />;
  const primary = (label: string, onClick: () => void) => (
    <Button size="small" variant="contained" color="primary" onClick={onClick}>
      {label}
    </Button>
  );
  if (!agent || ready) {
    // The steps above, or the setup itself.
  } else if (failed) {
    body = (
      <Note testId="new-epoch-failed">
        Could not read this agent&apos;s environments. Close and try again.
      </Note>
    );
  } else if (loading) {
    body = (
      <Note testId="new-epoch-loading">{`Reading ${agent.name}'s environments…`}</Note>
    );
  } else if (notEditable) {
    body = (
      <Note testId="new-epoch-not-editable">
        {`${agent.name} runs outside Future AGI, so an epoch can't change it yet. Epoch changes agents uploaded to Future AGI or connected from GitHub. Debug failures on a finished run still gives a diagnosis.`}
      </Note>
    );
  } else if (noEnvironment) {
    body = (
      <Stack spacing={2.5}>
        <Note testId="new-epoch-no-environment">
          {`${agent.name} has no environment yet. An epoch is scored in one, so it's built first.`}
        </Note>
        <Steps title="What happens next" steps={WHAT_HAPPENS_NEXT} />
      </Stack>
    );
    action = primary("Build environment", () => setBuilding(true));
  } else if (!sourceRunId) {
    body = (
      <Note testId="new-epoch-no-run">
        {`${environment.name} has no run yet. An epoch starts from one, to see what fails. Run a simulation there first.`}
      </Note>
    );
    action = primary("Open environment", () =>
      go(paths.dashboard.simulate.environments.detail(environment.id)),
    );
  } else if (!settled) {
    body = (
      <Note testId="new-epoch-loading">{`Reading ${environment.name}'s newest run…`}</Note>
    );
  } else if (running) {
    const name = fixName(running);
    body = (
      <Note testId="new-epoch-running">
        {`${name} is already running in ${environment.name}. One epoch runs in an environment at a time.`}
      </Note>
    );
    action = primary(`Open ${name}`, () =>
      go(
        paths.dashboard.simulate.environments.improvement(
          environment.id,
          running.id,
        ),
      ),
    );
  } else {
    body = (
      <Note testId="new-epoch-loading">{`Finding the epoch running in ${environment.name}…`}</Note>
    );
  }

  // One setup throughout, so the agent field keeps its place and focus as the
  // form appears under it.
  return (
    <SideDrawer open={open} onClose={onClose} width={{ xs: "100%", sm: 640 }}>
      <LaunchFixSetup
        open={open}
        onClose={onClose}
        envId={ready ? environment?.id : undefined}
        sourceRunId={ready ? sourceRunId : undefined}
        title={TITLE}
        subtitle={subtitleFor(agent, ready, lockedAgent, notEditable)}
        lead={lead}
        idle={{ body, action }}
        navigateState={backTo ? { backTo } : undefined}
      />
      {building && agent && (
        <BuildEnvironmentDialog
          open
          agent={agent}
          onClose={() => setBuilding(false)}
        />
      )}
    </SideDrawer>
  );
}
