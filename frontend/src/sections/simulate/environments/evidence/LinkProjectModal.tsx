import { useMemo, useState } from "react";
import {
  Alert,
  Autocomplete,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useLinkObserveProject } from "src/api/agents/agentDetail";
import { useCodeAgentEnvironments } from "src/api/errorFeed/epochFromIssue";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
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

interface LinkProjectModalProps {
  projectId: string;
  onClose: () => void;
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
  onClose,
  onLinked,
}: LinkProjectModalProps) {
  const environments = useCodeAgentEnvironments({ enabled: true });
  const agents = useMemo(
    () => agentsOf((environments.data as EnvironmentRow[] | undefined) ?? []),
    [environments.data],
  );
  const [picked, setPicked] = useState<AgentChoice | null>(null);
  const link = useLinkObserveProject(picked?.id);

  const onSubmit = () => {
    if (!picked) return;
    link.mutate(
      { projectId },
      { onSuccess: () => onLinked(picked.environmentId) },
    );
  };

  const none = environments.isSuccess && !agents.length;
  let body;
  if (environments.isLoading) {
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
        {link.error ? (
          <Alert severity="error">
            {errorMessage(link.error) || HANDOFF_COPY.linkError}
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
      // With nothing to link, Close is the only way out.
      actionBtnTitle={none ? HANDOFF_COPY.close : HANDOFF_COPY.linkAndContinue}
      hideCancelBtn={none}
      isValid={none || Boolean(picked)}
      isLoading={link.isPending}
      onSubmit={none ? onClose : onSubmit}
    >
      {body}
    </ModalWrapper>
  );
}
