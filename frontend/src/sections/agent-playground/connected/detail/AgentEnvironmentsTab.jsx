import PropTypes from "prop-types";
import React from "react";
import { useNavigate } from "react-router-dom";
import { useSnackbar } from "notistack";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import {
  useAgentEnvironments,
  useSetEnvironmentPolicy,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import EmptyContent from "src/components/empty-content";
import ErrorState from "src/components/error-state";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { paths } from "src/routes/paths";
import { StockDensity } from "src/theme/stock-density";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import StatusPill from "src/sections/simulate/environments/components/StatusPill";
import BuildEnvironmentButton from "./BuildEnvironmentButton";
import { canFollow, isBehind, policyLabel } from "./environmentPolicy";
import { Card, LineSkeleton, Row } from "./bits";
import { MONO, ago, formatRate, rateTone } from "./format";
import { isRunning, pairLabel } from "./runFacts";
import useAgentRoute from "./useAgentRoute";

const COLUMNS = ["Environment", "Testing", "Last result", "Status", ""];
const TEMPLATE =
  "minmax(0, 1.4fr) minmax(0, 0.6fr) minmax(0, 1.8fr) minmax(0, 1.3fr) 180px";
const SKELETON_ROWS = 3;

function LastResult({ env }) {
  const run = env.lastRun;
  if (!run) {
    return (
      <Box component="span" sx={{ color: "text.secondary" }}>
        No runs yet
      </Box>
    );
  }
  const rest = [
    pairLabel(run),
    run.completedAt ? ago(run.completedAt) : `started ${ago(run.startedAt)}`,
  ].filter(Boolean);
  // Like Overview: a run still going has no final rate yet.
  const rate = isRunning(run) ? null : run.passRate;
  return (
    <>
      {rate != null && (
        <Box component="span" sx={{ fontWeight: 500, color: rateTone(rate) }}>
          {formatRate(rate)}
        </Box>
      )}
      <Box component="span" sx={{ color: "text.secondary" }}>
        {`${rate != null ? " · " : ""}${rest.join(" · ")}`}
      </Box>
    </>
  );
}

LastResult.propTypes = { env: PropTypes.object.isRequired };

/** Environments: every environment testing this agent and how it last did. */
export default function AgentEnvironmentsTab() {
  const { agentId, agent } = useAgentRoute();
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const setPolicy = useSetEnvironmentPolicy(agentId);
  const {
    data: envs,
    isLoading,
    isError,
    error,
  } = useAgentEnvironments(agentId);
  const open = (env) =>
    navigate(paths.dashboard.simulate.environments.detail(env.id));

  const followProduction = (env) =>
    setPolicy.mutate(
      { environmentId: env.id, policy: "follow" },
      {
        onSuccess: () =>
          enqueueSnackbar(`${env.name} now tests what's in production`, {
            variant: "success",
          }),
        onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
      },
    );

  if (!isLoading && !isError && !envs?.length) {
    return (
      <EmptyContent
        filled
        icon="solar:globe-linear"
        title="Not used in any environment yet"
        description="An environment gives this agent a world to act in: tools, seeded data, rules and scenarios to run."
        action={
          <BuildEnvironmentButton agent={agent} canEdit={canEdit} primary />
        }
        sx={{ height: "auto", flexGrow: 0, py: 5 }}
      />
    );
  }

  let body;
  if (isError && !envs) {
    body = (
      <ErrorState
        title="Couldn't load environments"
        detail={error?.message}
        sx={{ height: "auto", py: 4 }}
      />
    );
  } else if (isLoading) {
    body = (
      <StockDensity>
        <Row header cells={COLUMNS} template={TEMPLATE} />
        {Array.from({ length: SKELETON_ROWS }, (_, i) => (
          <Row
            // eslint-disable-next-line react/no-array-index-key
            key={i}
            template={TEMPLATE}
            cells={[
              <LineSkeleton
                key="name"
                width={140}
                data-testid="environment-row-skeleton"
              />,
              <LineSkeleton key="testing" width={24} />,
              <LineSkeleton key="last" width={150} />,
              <Skeleton
                key="status"
                variant="rounded"
                width={62}
                height={24}
                sx={{ borderRadius: "4px" }}
              />,
              <Skeleton key="open" variant="rounded" width={56} height={24} />,
            ]}
          />
        ))}
      </StockDensity>
    );
  } else {
    body = (
      <>
        <Row header cells={COLUMNS} template={TEMPLATE} />
        {envs.map((env) => {
          const behind = isBehind(env, agent);
          return (
            <Row
              key={env.id}
              template={TEMPLATE}
              cells={[
                <Box
                  component="span"
                  key="name"
                  sx={{
                    fontWeight: 500,
                    display: "block",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                >
                  {env.name}
                </Box>,
                <Box
                  component="span"
                  key="testing"
                  data-testid={`testing-${env.id}`}
                  sx={{ fontFamily: MONO }}
                >
                  {env.agentVersion ? `v${env.agentVersion.number}` : "—"}
                </Box>,
                <Box
                  component="span"
                  key="last"
                  data-testid={`last-result-${env.id}`}
                >
                  <LastResult env={env} />
                </Box>,
                <Stack
                  key="status"
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ minWidth: 0 }}
                >
                  <Box
                    data-testid={`env-status-${env.id}`}
                    sx={{ display: "flex", flexShrink: 0 }}
                  >
                    <StatusPill status={env.status} />
                  </Box>
                  <Box
                    component="span"
                    data-testid={`policy-${env.id}`}
                    sx={{
                      color: behind ? "text.primary" : "text.secondary",
                      fontWeight: behind ? 600 : 400,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {policyLabel(env, agent)}
                  </Box>
                </Stack>,
                <Stack
                  key="open"
                  direction="row"
                  justifyContent="flex-end"
                  spacing={0.75}
                >
                  {canEdit && canFollow(env, agent) && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={setPolicy.isPending}
                      onClick={() => followProduction(env)}
                    >
                      {behind ? "Default to production" : "Follow production"}
                    </Button>
                  )}
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    onClick={() => open(env)}
                  >
                    Open
                  </Button>
                </Stack>,
              ]}
            />
          );
        })}
      </>
    );
  }

  // Wrapped, so the page's bottom gap falls below the card, not inside it.
  return (
    <Box>
      <Card
        title="Environments testing this agent"
        action={
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              Each environment tests the version in production unless its
              default says otherwise
            </Typography>
            <BuildEnvironmentButton agent={agent} canEdit={canEdit} primary />
          </Stack>
        }
      >
        {body}
      </Card>
    </Box>
  );
}
