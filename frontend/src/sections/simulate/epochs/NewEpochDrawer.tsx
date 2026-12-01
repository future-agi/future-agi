import { useEffect, useMemo, useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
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
  useEnvironmentFixRuns,
  useFixLaunchOptions,
} from "src/api/simulate-environments/fixRuns";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import useConnectAgentPath from "src/sections/agent-playground/useConnectAgentPath";
import BuildEnvironmentDialog from "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog";
import {
  modalityIcon,
  modalityLabel,
  sourceLabel,
} from "src/sections/agent-playground/connected/connectedAgentLabels";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import {
  LaunchFixSetup,
  RunEpochButton,
  SetupFooter,
  SetupFrame,
} from "src/sections/simulate/environments/workspace/improvements/LaunchFixDialog";
import { fixName } from "src/sections/simulate/environments/workspace/improvements/fixRunView";

// The picker shows one page of the search's matches; typing finds any agent.
const AGENT_OPTIONS = 25;
// The environments list's largest page; an agent's environments are read to the end.
const ENVIRONMENTS_PAGE = 100;
const LIVE_STATES = [...FIX_LIVE_STATES];
const TITLE_ID = "new-epoch-title";
const TITLE = "New epoch";
const SUBTITLE =
  "Pick the agent to improve. It runs in the agent's main environment, the first one built for it.";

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
  epoch_pickable: boolean;
  created_at: string;
  last_run: { test_execution_id: string; run_number: number | null } | null;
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
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = query;
  useEffect(() => {
    if (hasNextPage && !isFetchingNextPage) fetchNextPage();
  }, [hasNextPage, isFetchingNextPage, fetchNextPage]);
  const environments = useMemo(
    () =>
      (query.data?.pages ?? [])
        .flatMap((page) => page.results ?? [])
        .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at)),
    [query.data],
  );
  return {
    environments,
    loading: !!agentId && (query.isLoading || !!hasNextPage),
    failed: !!query.error,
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

function AgentIcon({ agent }: { agent: AgentChoice }) {
  const icon = modalityIcon(agent);
  return icon ? (
    <Iconify
      icon={icon}
      width={16}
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
  const options = (data?.items ?? []) as AgentChoice[];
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
      getOptionLabel={(agent) => agent.name}
      onChange={(_e, agent) => onChange(agent)}
      onInputChange={(_e, text, reason) => {
        if (reason === "input") setSearch(text);
        if (reason === "clear" || reason === "reset") setSearch("");
      }}
      noOptionsText={query ? "No agent matches" : "No agents yet"}
      renderOption={(props, agent) => (
        <Box component="li" {...props} key={agent.id}>
          <Stack direction="row" spacing={1} alignItems="flex-start">
            <AgentIcon agent={agent} />
            <Box minWidth={0}>
              <Typography sx={{ typography: "s1" }}>{agent.name}</Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {agentLine(agent)}
              </Typography>
            </Box>
          </Stack>
        </Box>
      )}
      renderInput={(params) => (
        <TextField
          {...params}
          placeholder="Search agents"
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
  return (
    <Typography
      sx={{ typography: "s1", color: "text.secondary" }}
      data-testid={testId}
    >
      {children}
    </Typography>
  );
}

// The Epochs page's New epoch: pick the agent, and the same Run Epoch setup a
// run's Debug failures opens appears under it, in its main environment. An
// agent with no environment builds one first; one already improving there
// opens that epoch instead of starting a second.
export default function NewEpochDrawer({
  open,
  onClose,
  backTo,
}: {
  open: boolean;
  onClose: () => void;
  backTo?: string;
}) {
  const navigate = useNavigate();
  const connectPath = useConnectAgentPath();
  const [agent, setAgent] = useState<AgentChoice | null>(null);
  const [picked, setPicked] = useState("");
  const [building, setBuilding] = useState(false);
  const withEnvironments = !!agent && agent.environmentCount > 0;
  const {
    environments: all,
    loading,
    failed,
  } = useAgentEnvironments(withEnvironments ? agent.id : null);
  const pickable = all.filter((env) => env.epoch_pickable);
  const environment =
    pickable.find((env) => env.id === picked) ??
    pickable.find(hasRun) ??
    pickable[0];
  const sourceRunId = environment?.last_run?.test_execution_id;
  const { options } = useFixLaunchOptions(sourceRunId, {
    enabled: open && !!sourceRunId,
  });
  // An epoch already runs there: the newest live one of the environment is it,
  // since only one runs at a time.
  const runningThere = options?.blocked?.code === "fix_run_active";
  const live = useEnvironmentFixRuns(runningThere ? environment?.id : null, {
    pageSize: 1,
    states: LIVE_STATES,
  });
  const running = (live.fixes[0] ?? null) as RunningEpoch | null;
  const findingRunning = runningThere && live.isLoading;

  const close = () => {
    setAgent(null);
    setPicked("");
    onClose();
  };
  const go = (to: string) => {
    close();
    navigate(to, backTo ? { state: { backTo } } : undefined);
  };

  // "Voice · Upload · runs in Booking line · 2 more environments"
  const more = pickable.length - 1;
  const helper =
    agent && environment
      ? [
          ...agentFacts(agent),
          `runs in ${environment.name}`,
          ...(more > 0 ? [`${plural(more, "more environment")}`] : []),
        ].join(" · ")
      : null;

  const lead = (
    <Stack spacing={2}>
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
            setAgent(next);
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

  // The setup, once there is a run to start from and nothing running there.
  if (
    agent &&
    environment &&
    sourceRunId &&
    !findingRunning &&
    !(runningThere && running)
  ) {
    return (
      <SideDrawer open={open} onClose={close} width={640}>
        <LaunchFixSetup
          open={open}
          onClose={close}
          envId={environment.id}
          sourceRunId={sourceRunId}
          // The setup's own subtitle: what it searches for, scored where.
          title={TITLE}
          lead={lead}
          navigateState={backTo ? { backTo } : undefined}
        />
      </SideDrawer>
    );
  }

  let body: React.ReactNode = (
    <Steps title="How an epoch runs" steps={HOW_AN_EPOCH_RUNS} />
  );
  let action: React.ReactNode = <RunEpochButton disabled />;
  // Counted but none listed (one still in review, say) reads as none yet.
  const noEnvironment =
    !!agent && (!withEnvironments || (!loading && !failed && !all.length));
  if (agent && noEnvironment) {
    body = (
      <Stack spacing={2.5}>
        <Note testId="new-epoch-no-environment">
          {`${agent.name} has no environment yet. An epoch is scored in one, so it's built first.`}
        </Note>
        <Steps title="What happens next" steps={WHAT_HAPPENS_NEXT} />
      </Stack>
    );
    action = (
      <Button
        size="small"
        variant="contained"
        color="primary"
        onClick={() => setBuilding(true)}
      >
        Build environment
      </Button>
    );
  } else if (agent && (loading || findingRunning)) {
    body = (
      <Note testId="new-epoch-loading">{`Reading ${agent.name}'s environments…`}</Note>
    );
  } else if (agent && failed) {
    body = (
      <Note testId="new-epoch-failed">
        Could not read this agent&apos;s environments. Close and try again.
      </Note>
    );
  } else if (agent && !pickable.length) {
    body = (
      <Note testId="new-epoch-not-editable">
        {`Epoch changes agents uploaded to Future AGI or connected from GitHub. ${agent.name} runs outside Future AGI, so an epoch can't change it yet.`}
      </Note>
    );
  } else if (agent && environment && !sourceRunId) {
    body = (
      <Note testId="new-epoch-no-run">
        {`${environment.name} has no run yet. An epoch starts from one, to see what fails. Run a simulation there first.`}
      </Note>
    );
    action = (
      <Button
        size="small"
        variant="contained"
        color="primary"
        onClick={() =>
          go(paths.dashboard.simulate.environments.detail(environment.id))
        }
      >
        Open environment
      </Button>
    );
  } else if (agent && environment && running) {
    const name = fixName(running);
    body = (
      <Note testId="new-epoch-running">
        {`${name} is already improving ${agent.name} in ${environment.name}. One epoch runs in an environment at a time.`}
      </Note>
    );
    action = (
      <Button
        size="small"
        variant="contained"
        color="primary"
        onClick={() =>
          go(
            paths.dashboard.simulate.environments.improvement(
              environment.id,
              running.id,
            ),
          )
        }
      >
        {`Open ${name}`}
      </Button>
    );
  }

  return (
    <SideDrawer open={open} onClose={close} width={640}>
      <SetupFrame
        titleId={TITLE_ID}
        title={TITLE}
        subtitle={SUBTITLE}
        footer={<SetupFooter onCancel={close}>{action}</SetupFooter>}
      >
        {lead}
        <Box sx={{ mt: 3 }}>{body}</Box>
      </SetupFrame>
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
