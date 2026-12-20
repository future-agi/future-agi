import { useState } from "react";
import { Alert, Box, Button, Stack } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import {
  useAgentDetail,
  useEnvironmentObservability,
  useLinkObserveProject,
  useSetObservability,
} from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import ObserveProjectPicker, {
  type ObserveProjectOption,
} from "src/sections/agent-playground/connected/detail/ObserveProjectPicker";
import useSimulationAccess from "../hooks/useSimulationAccess";
import DraftSettings from "./DraftSettings";
import ObservePicker from "./ObservePicker";
import ProductionOffState from "./ProductionOffState";
import type {
  ObserveKind,
  ObservePicks,
  ObservePreselect,
  SourcePanelProps,
} from "./sourcePanel";
import { HANDOFF_COPY, OBSERVE_COPY } from "./reviewCopy";

export interface AgentDetail {
  id: string;
  name: string | null;
  agentKind: string | null;
  agentType?: string | null;
  observabilityEnabled?: boolean;
  observeProject: { id: string; name: string } | null;
}

// A2-L: the environment's agent has no Observe project yet. A hosted agent
// turns on observability (which creates its project); a code, endpoint, or
// unsetup agent links an existing Observe project in place.
export function NotLinkedProject({
  agent,
  environmentId,
  onLinked,
}: {
  agent: AgentDetail;
  environmentId?: string;
  onLinked?: () => void;
}) {
  const { canEdit } = useSimulationAccess();
  const [picked, setPicked] = useState<ObserveProjectOption | null>(null);
  const envObs = useEnvironmentObservability(environmentId, agent.id);
  const link = useLinkObserveProject(agent.id);
  const observe = useSetObservability(agent.id);
  const name = agent.name || OBSERVE_COPY.agentFallback;
  const hosted = agent.agentKind === "hosted";
  const write = environmentId ? envObs : hosted ? observe : link;

  return (
    <Box sx={{ p: 2.5 }} data-testid="observe-not-linked">
      <EmptyState
        variant="no-results"
        icon="solar:link-linear"
        title={OBSERVE_COPY.notLinkedTitle(name)}
        description={
          canEdit
            ? hosted
              ? OBSERVE_COPY.hostedBody(name)
              : OBSERVE_COPY.notLinkedBody
            : OBSERVE_COPY.noEditRights
        }
        action={
          hosted ? (
            <LoadingButton
              size="small"
              variant="contained"
              color="primary"
              disabled={!canEdit}
              loading={write.isPending}
              onClick={() =>
                (environmentId ? envObs : observe).mutate(
                  { enabled: true },
                  { onSuccess: () => onLinked?.() },
                )
              }
            >
              {OBSERVE_COPY.turnOn}
            </LoadingButton>
          ) : undefined
        }
      />
      {!hosted ? (
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ maxWidth: 480, mx: "auto" }}
        >
          <ObserveProjectPicker
            value={picked}
            onChange={setPicked}
            disabled={!canEdit}
            enabled={canEdit}
          />
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            disabled={!picked || !canEdit}
            loading={write.isPending}
            onClick={() =>
              picked &&
              (environmentId ? envObs : link).mutate(
                { projectId: picked.id },
                { onSuccess: () => onLinked?.() },
              )
            }
          >
            {OBSERVE_COPY.linkProject}
          </LoadingButton>
        </Stack>
      ) : null}
      {write.error ? (
        <Alert severity="error" sx={{ mt: 1.5, maxWidth: 480, mx: "auto" }}>
          {errorMessage(
            write.error,
            hosted ? OBSERVE_COPY.turnOnError : HANDOFF_COPY.linkError,
          )}
        </Alert>
      ) : null}
    </Box>
  );
}

// A2: "From production" in the Add scenarios drawer. The environment already
// knows its agent, and the agent its Observe project, so the person only picks
// the sessions, traces or calls; then the shared Draft settings. Every step
// stays in the drawer; the only way out is "Open in Observe ↗", in a new tab.
export default function ObservePanel({
  env,
  preselected,
  allowProductionScenarios = true,
  onCreated,
  onSelectSource,
  onClose,
  footer,
}: SourcePanelProps<ObservePreselect>) {
  const agentId = env.testSubject?.id ?? null;
  const agent = useAgentDetail(allowProductionScenarios ? agentId : null);
  // The picks live here, so Change selection in Draft settings keeps them.
  const [picks, setPicks] = useState<
    (ObservePicks & { kind: ObserveKind }) | null
  >(null);
  const [settings, setSettings] = useState(false);
  const detail = agent.data as AgentDetail | undefined;
  const project = detail?.observeProject ?? null;

  if (!allowProductionScenarios)
    return (
      <ProductionOffState
        envId={env.id}
        onSelectSource={onSelectSource}
        onClose={onClose}
      />
    );

  if (!agentId)
    return (
      <Box sx={{ p: 2.5 }}>
        <EmptyState
          variant="no-results"
          icon="solar:server-linear"
          title={OBSERVE_COPY.noAgentTitle}
          description={OBSERVE_COPY.noAgentBody}
          action={
            <Button
              size="small"
              variant="outlined"
              onClick={() => onSelectSource("dataset")}
            >
              From a dataset
            </Button>
          }
        />
      </Box>
    );
  if (agent.isLoading)
    return (
      <Box sx={{ p: 2.5 }}>
        <ContentSkeleton variant="rows" rows={4} />
      </Box>
    );
  if (agent.error || !detail)
    return (
      <Box sx={{ p: 2.5 }}>
        <ErrorState
          title={OBSERVE_COPY.loadError}
          onRetry={() => agent.refetch()}
        />
      </Box>
    );

  if (!project) return <NotLinkedProject agent={detail} environmentId={env.id} />;

  const hosted = detail.agentKind === "hosted";
  const voice =
    hosted ||
    (detail.agentType === "voice" && Boolean(detail.observabilityEnabled));

  // The picker stays mounted under Draft settings, so "Change selection" finds
  // the list, its filters and its picks as they were. Only the step in view
  // gets the footer: a portal ignores the hidden box.
  return (
    <>
      <Box sx={{ display: settings ? "none" : "block" }}>
        <ObservePicker
          env={env}
          project={project}
          voice={voice}
          preselected={preselected ?? null}
          footer={settings ? null : footer}
          onContinue={(next) => {
            setPicks(next);
            setSettings(true);
          }}
        />
      </Box>
      {settings && picks ? (
        <DraftSettings
          env={env}
          allowProductionScenarios={allowProductionScenarios}
          kind={picks.kind}
          picks={picks}
          onCreated={onCreated}
          onBack={() => setSettings(false)}
          footer={footer}
        />
      ) : null}
    </>
  );
}
