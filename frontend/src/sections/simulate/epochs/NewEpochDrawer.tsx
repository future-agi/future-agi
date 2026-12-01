import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import { RouterLink } from "src/routes/components";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { useFixLaunchOptions } from "src/api/simulate-environments/fixRuns";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import useConnectAgentPath from "src/sections/agent-playground/useConnectAgentPath";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import LaunchFixDialog from "src/sections/simulate/environments/workspace/improvements/LaunchFixDialog";
import { blockerOf } from "src/sections/simulate/environments/workspace/improvements/launchFormView";
import { blockerHint } from "src/sections/simulate/environments/workspace/improvements/epochBlockers";
import {
  formatCredits,
  formatMinutes,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";

// The Agent menu lists the first page of agents that have an environment.
const AGENT_OPTIONS_LIMIT = 100;
const ENVIRONMENT_OPTIONS_LIMIT = 100;

interface AgentEnvironment {
  id: string;
  name: string;
  epoch_pickable: boolean;
  created_at: string;
  last_run: { test_execution_id: string; run_number: number | null } | null;
}

interface ConnectedAgent {
  id: string;
  name: string;
}

// An Epoch starts from a run: the environment's newest one. Only an environment
// whose agent Epoch can change, and that has run, can start one.
const startable = (env: AgentEnvironment) =>
  env.epoch_pickable && !!env.last_run;

const startLine = (environment?: string, run?: number | null): string => {
  if (!environment)
    return "Starts from the environment's newest run, to see what fails.";
  const from = run == null ? "the newest run" : `Run ${run}, the newest run,`;
  return `Starts from ${from} in ${environment}, to see what fails.`;
};

function useAgentEnvironments(agentId: string) {
  const { data, isLoading } = useQuery({
    queryKey: ["epochs-page", "agent-environments", agentId],
    queryFn: () =>
      listHarnessEnvironments({
        page: 1,
        limit: ENVIRONMENT_OPTIONS_LIMIT,
        agentDefinitionId: agentId,
      }),
    enabled: !!agentId,
  });
  // The agent's main environment leads: the first one built for it.
  const environments = ((data?.results ?? []) as AgentEnvironment[])
    .filter(startable)
    .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
  return { environments, isLoading: !!agentId && isLoading };
}

function Step({ n, children }: { n: number; children: React.ReactNode }) {
  return (
    <Stack direction="row" spacing={1.25} alignItems="flex-start">
      <Box
        sx={{
          width: 20,
          height: 20,
          flexShrink: 0,
          borderRadius: "50%",
          border: "1px solid",
          borderColor: "divider",
          display: "grid",
          placeItems: "center",
          typography: "s3",
          color: "text.subtitle",
        }}
      >
        {n}
      </Box>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {children}
      </Typography>
    </Stack>
  );
}

// The Epochs page's New epoch: pick the agent, and the environment when it has
// more than one, then review the Run Epoch form, prefilled from the run's
// launch options, before it starts.
export default function NewEpochDrawer({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [agentId, setAgentId] = useState("");
  const [picked, setPicked] = useState("");
  const [reviewing, setReviewing] = useState(false);
  const connectPath = useConnectAgentPath();
  const { data: agents } = useConnectedAgents({
    page: 0,
    pageSize: AGENT_OPTIONS_LIMIT,
    search: "",
    filters: { environments: ["with"] },
  });
  const agentOptions = (agents?.items ?? []) as ConnectedAgent[];
  const { environments, isLoading: environmentsLoading } =
    useAgentEnvironments(agentId);
  const environment =
    environments.find((env) => env.id === picked) ?? environments[0];
  const sourceRunId = environment?.last_run?.test_execution_id;
  const { options, error: optionsError } = useFixLaunchOptions(sourceRunId, {
    enabled: open && !!sourceRunId,
  });

  const close = () => {
    setAgentId("");
    setPicked("");
    setReviewing(false);
    onClose();
  };

  const blocker = options
    ? blockerOf(options, options.suggested.target_scenario_keys.length)
    : null;
  const blocked = blocker
    ? [blocker.message, blockerHint(blocker.code)].filter(Boolean).join(" ")
    : null;
  const noEnvironment = !!agentId && !environmentsLoading && !environment;
  const canRun = !!options && !blocked;

  if (reviewing && environment && sourceRunId) {
    return (
      <LaunchFixDialog
        open
        onClose={close}
        envId={environment.id}
        sourceRunId={sourceRunId}
      />
    );
  }

  return (
    <SideDrawer open={open} onClose={close} width={480}>
      <Stack
        role="dialog"
        aria-labelledby="new-epoch-title"
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            id="new-epoch-title"
            sx={{ typography: "s1", fontWeight: 600 }}
          >
            New epoch
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            Pick the agent to improve. It runs in that agent&apos;s main
            environment, the first one built for it.
          </Typography>
        </Box>

        <Stack
          spacing={2.5}
          sx={{ px: 2.5, py: 2, overflowY: "auto", flex: 1, minHeight: 0 }}
        >
          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 500, mb: 0.75 }}>
              Agent
            </Typography>
            <TextField
              select
              fullWidth
              size="small"
              value={agentId}
              onChange={(e) => {
                setAgentId(e.target.value);
                setPicked("");
              }}
              SelectProps={{
                displayEmpty: true,
                SelectDisplayProps: { "aria-label": "Agent" },
                MenuProps: { PaperProps: { sx: { maxHeight: 320 } } },
              }}
            >
              <MenuItem value="" disabled sx={{ typography: "s2" }}>
                Choose an agent
              </MenuItem>
              {agentOptions.map((agent) => (
                <MenuItem
                  key={agent.id}
                  value={agent.id}
                  sx={{ typography: "s2" }}
                >
                  {agent.name}
                </MenuItem>
              ))}
            </TextField>
            {agents && agentOptions.length === 0 && (
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mt: 0.75 }}
              >
                No agent has an environment yet. An epoch is scored in one.
              </Typography>
            )}
            {!agentId && (
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mt: 0.75 }}
              >
                Agent not connected yet?{" "}
                <Link
                  component={RouterLink}
                  href={connectPath}
                  underline="hover"
                >
                  Connect it
                </Link>
              </Typography>
            )}
          </Box>

          {environments.length > 1 && (
            <Box>
              <Typography sx={{ typography: "s2", fontWeight: 500, mb: 0.75 }}>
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
                {environments.map((env) => (
                  <MenuItem
                    key={env.id}
                    value={env.id}
                    sx={{ typography: "s2" }}
                  >
                    {env.name}
                  </MenuItem>
                ))}
              </TextField>
            </Box>
          )}

          {noEnvironment && (
            <Typography
              sx={{ typography: "s2", color: "text.secondary" }}
              data-testid="new-epoch-no-run"
            >
              None of this agent&apos;s environments has a finished run that an
              epoch can start from. Run a simulation on one first.
            </Typography>
          )}
          {optionsError && (
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Could not load this environment&apos;s newest run. Try again.
            </Typography>
          )}
          {blocked && (
            <Typography
              sx={{ typography: "s2", color: "text.secondary" }}
              data-testid="new-epoch-blocked"
            >
              {blocked}
            </Typography>
          )}

          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 500, mb: 1.25 }}>
              How an epoch runs
            </Typography>
            <Stack spacing={1.25}>
              <Step n={1}>
                {startLine(environment?.name, options?.source_run.number)}
              </Step>
              <Step n={2}>
                {options
                  ? `Tries changes within ${formatCredits(options.defaults.budget_credits)} or ${formatMinutes(options.defaults.max_minutes)} for the whole epoch.`
                  : "Tries changes within the epoch's credit and time limits."}
              </Step>
              <Step n={3}>
                Proves the best on held-back and must-pass scenarios.
              </Step>
            </Stack>
          </Box>
        </Stack>

        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Button size="small" variant="outlined" onClick={close}>
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun}
            onClick={() => setReviewing(true)}
          >
            Run Epoch
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}
