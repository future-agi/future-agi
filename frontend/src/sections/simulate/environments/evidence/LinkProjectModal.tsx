import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Autocomplete,
  Button,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  useAgentDetail,
  useEnvironmentObservability,
} from "src/api/agents/agentDetail";
import {
  linkedEnvironmentsKey,
  type LinkedEnvironment,
} from "src/api/simulate-environments/evidenceReview";
import { useCodeAgentEnvironments } from "src/api/errorFeed/epochFromIssue";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { AGENT_WAY_PREFIX, BUILD_PARAM } from "../buildDrawer/buildDraft";
import { NEW_ENVIRONMENT } from "../workspace/returnToTopic";
import { HANDOFF_COPY } from "./reviewCopy";

interface EnvironmentRow {
  id: string;
  name: string;
  agent?: { id: string; name: string | null } | null;
}

interface AgentChoice {
  id: string;
  name: string;
  // The agent's newest environment: where its scenarios are added.
  environmentId: string;
}

export interface LinkedAgentRef {
  id: string;
  name?: string | null;
}

interface LinkProjectModalProps {
  projectId: string;
  linkedAgent?: LinkedAgentRef | null;
  nonReadyEnvironments?: LinkedEnvironment[];
  onClose: () => void;
  // Before the person leaves for an environment that takes nothing yet, or
  // (NEW_ENVIRONMENT) to build one, so the opener can keep a way back.
  onLeave?: (environmentId: string) => void;
  // The project is linked: go on into this environment's drawer.
  onLinked: (environmentId: string) => void;
}

// One agent per row, each with its newest environment. Only code agents can
// take a project; a hosted agent's project comes from its observability.
const agentsOf = (environments: EnvironmentRow[]): AgentChoice[] => {
  const seen = new Map<string, AgentChoice>();
  environments.forEach((env) => {
    const agent = env.agent;
    if (!agent?.id || seen.has(agent.id)) return;
    seen.set(agent.id, {
      id: agent.id,
      name: agent.name || env.name,
      environmentId: env.id,
    });
  });
  return [...seen.values()];
};

// A1-L: an Observe project no agent is linked to. The person picks the agent
// whose production traffic this is, it is linked here, and the hand-off goes
// on. No toast and no page sends them elsewhere.
export default function LinkProjectModal({
  projectId,
  linkedAgent = null,
  nonReadyEnvironments = [],
  onClose,
  onLeave,
  onLinked,
}: LinkProjectModalProps) {
  const navigate = useNavigate();
  const hasLinkedAgent = Boolean(linkedAgent?.id);
  const hasNonReadyEnv = nonReadyEnvironments.length > 0;
  const alreadyLinked = hasLinkedAgent || hasNonReadyEnv;
  const environments = useCodeAgentEnvironments({ enabled: !alreadyLinked });
  const agents = useMemo(
    () => agentsOf((environments.data as EnvironmentRow[] | undefined) ?? []),
    [environments.data],
  );
  const queryClient = useQueryClient();
  const [picked, setPicked] = useState<AgentChoice | null>(null);
  const link = useEnvironmentObservability(picked?.environmentId, picked?.id);
  // An agent takes one project's traffic: linking this one moves the link off
  // the agent's current project, so the modal names it first.
  const detail = useAgentDetail(picked?.id);
  const current = (
    detail.data as { observeProject?: { id: string; name: string } | null }
  )?.observeProject;
  const moving = current && current.id !== projectId ? current : null;

  const buildEnvironmentTarget = hasLinkedAgent
    ? `${paths.dashboard.simulate.environments.root}?${BUILD_PARAM}=${AGENT_WAY_PREFIX}${linkedAgent!.id}`
    : `${paths.dashboard.simulate.environments.root}?${BUILD_PARAM}=1`;

  const leaveFor = (environmentId: string) => {
    onLeave?.(environmentId);
    onClose();
  };
  const onBuildEnvironment = () => {
    leaveFor(NEW_ENVIRONMENT);
    navigate(buildEnvironmentTarget);
  };

  const onSubmit = () => {
    if (alreadyLinked) {
      onBuildEnvironment();
      return;
    }
    if (!picked) return;
    link.mutate(
      { projectId },
      {
        onSuccess: () => {
          // Both projects' environment lists changed.
          [projectId, moving?.id].filter(Boolean).forEach((id) =>
            queryClient.invalidateQueries({
              queryKey: linkedEnvironmentsKey(id as string),
            }),
          );
          onLinked(picked.environmentId);
        },
      },
    );
  };

  const none = !alreadyLinked && environments.isSuccess && !agents.length;
  let body;
  if (alreadyLinked) {
    const agentName = linkedAgent?.name || "This agent";
    const firstNonReady = nonReadyEnvironments[0];
    const message = firstNonReady
      ? hasLinkedAgent
        ? HANDOFF_COPY.existingNotReadyBody(
            agentName,
            firstNonReady.name || firstNonReady.id,
            firstNonReady.status,
          )
        : HANDOFF_COPY.unlinkedNotReadyBody(
            firstNonReady.name || firstNonReady.id,
            firstNonReady.status,
          )
      : HANDOFF_COPY.noReadyEnvBody(agentName);
    body = (
      <Stack spacing={1.5} data-testid="linked-no-ready-env">
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {message}
        </Typography>
        {nonReadyEnvironments.length > 0 ? (
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            {nonReadyEnvironments.slice(0, 3).map((env) => (
              <Button
                key={env.id}
                size="small"
                variant="outlined"
                component={RouterLink}
                href={paths.dashboard.simulate.environments.detail(env.id)}
                onClick={() => leaveFor(env.id)}
              >
                {HANDOFF_COPY.openEnvironment(env.name || env.id)}
              </Button>
            ))}
          </Stack>
        ) : null}
      </Stack>
    );
  } else if (environments.isLoading) {
    body = <ContentSkeleton variant="rows" rows={2} />;
  } else if (environments.isError) {
    body = (
      <ErrorState
        title={HANDOFF_COPY.agentsError}
        onRetry={() => environments.refetch()}
      />
    );
  } else if (none) {
    body = (
      <EmptyState
        variant="no-results"
        icon="solar:link-linear"
        title={HANDOFF_COPY.noAgent}
        description={HANDOFF_COPY.noAgentBody}
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            component={RouterLink}
            href={buildEnvironmentTarget}
            onClick={() => leaveFor(NEW_ENVIRONMENT)}
          >
            {HANDOFF_COPY.buildEnvironment}
          </Button>
        }
      />
    );
  } else {
    body = (
      <Stack spacing={2}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {HANDOFF_COPY.linkBody}
        </Typography>
        <Autocomplete
          size="small"
          options={agents}
          value={picked}
          onChange={(_, value) => setPicked(value)}
          getOptionLabel={(option) => option.name}
          isOptionEqualToValue={(a, b) => a.id === b?.id}
          renderInput={(params) => (
            <TextField
              {...params}
              label={HANDOFF_COPY.agentLabel}
              placeholder={HANDOFF_COPY.agentPlaceholder}
            />
          )}
        />
        {moving && picked ? (
          <Alert severity="warning" data-testid="link-move">
            {HANDOFF_COPY.moveLink(picked.name, moving.name)}
          </Alert>
        ) : null}
        {link.error ? (
          <Alert severity="error">
            {errorMessage(link.error, HANDOFF_COPY.linkError)}
          </Alert>
        ) : null}
      </Stack>
    );
  }

  return (
    <ModalWrapper
      open
      onClose={onClose}
      title={HANDOFF_COPY.linkTitle}
      // With nothing to link, the footer's one button is Close, as a
      // secondary button: the empty state's Build environment leads on.
      actionBtnTitle={
        alreadyLinked
          ? HANDOFF_COPY.buildEnvironment
          : none
            ? HANDOFF_COPY.close
            : moving
              ? HANDOFF_COPY.moveAndContinue
              : HANDOFF_COPY.linkAndContinue
      }
      hideCancelBtn={none}
      actionBtnProps={none ? { variant: "outlined", color: "inherit" } : {}}
      // The picked agent's current link must be known before it moves.
      isValid={alreadyLinked || none || Boolean(picked && detail.isSuccess)}
      isLoading={!alreadyLinked && link.isPending}
      onSubmit={none ? onClose : onSubmit}
    >
      {body}
    </ModalWrapper>
  );
}
