import { startTransition, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { useStartAdaptation } from "src/api/harness/startEnvironment";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import AgentTracingProjectNote from "src/sections/agent-playground/connected/detail/AgentTracingProjectNote";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { takeReturnToTopic } from "../../../workspace/returnToTopic";
import { T12 } from "../../drawerStyles";
import { modalityOfWorld } from "../../worlds";
import AdaptProgress from "../AdaptProgress";
import AgentPicker from "../AgentPicker";
import ReadyAgentConnectSidebar, {
  READY_CONNECT_PARAM,
} from "../ReadyAgentConnectSidebar";
import WorldFitReport from "../WorldFitReport";
import { StartCard } from "../startBits";
import AdoptReview from "./AdoptReview";
import HostedAgentOffer from "./HostedAgentOffer";
import StartButtons from "./StartButtons";
import SuiteChoice from "./SuiteChoice";
import { adaptStepsOf, fitBlockOf, runRulesOf } from "./agentFitRules";
import { cardFooterSx } from "./cardFooterSx";
import {
  type StartMode,
  buildAdaptationRequest,
  isKeyConflict,
} from "./readyWorldRequests";
import { isLockedBenchmark, suitesOf } from "./readyWorldText";
import type { ReadyWorld } from "./readyWorld.types";
import { useAgentPairing } from "./useAgentPairing";
import { useChosenAgent } from "./useChosenAgent";
import { useStartKeys } from "./useStartKeys";

const startedPage = (jobId: string, mode: StartMode) =>
  mode === "run"
    ? paths.dashboard.simulate.environments.workspaceTab(jobId, "runs")
    : paths.dashboard.simulate.environments.detail(jobId);

interface UseTabProps {
  world: ReadyWorld;
  onBusyChange?: (busy: boolean) => void;
  onOtherWorld?: () => void;
}

/**
 * Use with my agent: pick a connected agent and see how it fits, the world's tools paired with
 * its own and the cases that pairing measures. Run the measurable cases straight away, or Adapt
 * to my agent: its design opens at once, and nothing is built until it's approved.
 */
export default function UseTab({
  world,
  onBusyChange,
  onOtherWorld,
}: UseTabProps) {
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const [connectParams, setConnectParams] = useSearchParams();
  const connecting = Boolean(connectParams.get(READY_CONNECT_PARAM));
  const lockedBenchmark = isLockedBenchmark(world);
  const modality = modalityOfWorld(world);
  const agentWord = modality === "voice" ? "voice" : "chat";

  const chosen = useChosenAgent({ modality, lockedBenchmark });
  const { agent, agentId, effectiveAgent, tracingAgent } = chosen;
  const [suiteId, setSuiteId] = useState(world.suite.id);
  const suites = suitesOf(world);
  const suite = suites.find((one) => one.id === suiteId) || suites[0];
  const { versionId, pairing, reading, retry, pair, clearPairing } =
    useAgentPairing({ agentId, hasAgent: Boolean(agent), suiteId: suite.id });
  const { version, fit, counted } = reading;

  // A failed creation request stays in the drawer with a retry. A started one
  // stays busy until its page opens.
  const starting = useStartAdaptation({ onStarted: takeReturnToTopic });
  const submitting = starting.isPending || starting.isSuccess;
  const { keys, renewKeys } = useStartKeys(versionId, suiteId, pairing);

  // Leaving the tab never leaves the drawer locked.
  const reportBusy = useRef(onBusyChange);
  useEffect(() => {
    reportBusy.current = onBusyChange;
  }, [onBusyChange]);
  useEffect(() => () => reportBusy.current?.(false), []);

  const choose = (id: string) => {
    chosen.choose(id);
    clearPairing();
    starting.reset();
  };
  const openConnect = () =>
    setConnectParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        next.set(READY_CONNECT_PARAM, "new");
        return next;
      },
      { replace: true },
    );
  const start = (mode: StartMode) => {
    if (submitting || !agent || !versionId || !fit) return;
    onBusyChange?.(true);
    starting.mutate(
      buildAdaptationRequest({
        world,
        suiteId: suite.id,
        agentVersionId: versionId,
        agentName: agent.name,
        rows: fit.rows,
        mode,
        idempotencyKey: keys[mode],
      }),
      {
        // Both choices open a durable page as soon as the job exists. Run mode keeps
        // its automatic preparation and execution; it never asks for design approval.
        onSuccess: ({ job }) =>
          startTransition(() => {
            navigate(startedPage(job.job_id, mode));
          }),
        onError: (failure) => {
          if (isKeyConflict(failure)) renewKeys();
        },
        onSettled: () => onBusyChange?.(false),
      },
    );
  };

  const block = agent ? fitBlockOf(reading) : null;
  const chatEndpoint =
    modality === "text" &&
    (effectiveAgent?.provider === "others" ||
      effectiveAgent?.source === "others" ||
      effectiveAgent?.source === "chat_endpoint");
  const rules = runRulesOf({ fit, counted, lockedBenchmark, chatEndpoint });

  return (
    <>
      <ReadyAgentConnectSidebar
        worldId={world.id}
        modality={modality}
        onBusyChange={onBusyChange}
        onConnected={(id: string) => {
          chosen.noteConnected(id);
          choose(id);
        }}
      />
      <Box sx={{ display: connecting ? "none" : undefined }}>
        <StartCard title="Use it with your agent">
          <Stack sx={{ p: 2 }} spacing={2}>
            <AgentPicker
              agents={chosen.agents}
              isLoading={chosen.isLoading}
              value={agentId}
              onChange={choose}
              modality={modality}
              disabled={submitting}
              onConnect={openConnect}
              subtitle={`Choose a ${agentWord} agent, or connect one here.`}
            />
            {modality !== "voice" && (
              <HostedAgentOffer
                world={world}
                disabled={submitting || !canEdit}
              />
            )}
            {chosen.connectedWrongType && (
              <Alert severity="info">
                Your agent was connected, but this world requires a {agentWord}{" "}
                agent. Choose a compatible agent.
              </Alert>
            )}
            {chosen.connectedUnread && (
              <Alert severity="error">
                Your agent was connected, but we couldn&apos;t reload it.
                Refresh to select it.
              </Alert>
            )}
            {tracingAgent && (
              <AgentTracingProjectNote
                agent={tracingAgent}
                canEdit={canEdit}
                showObservabilitySwitch={false}
                onLinked={(project) =>
                  chosen.noteLinked(tracingAgent.id, project)
                }
              />
            )}
            {agent && fit && (
              <WorldFitReport
                agentName={agent.name}
                fit={fit}
                counting={!counted}
                disabled={submitting}
                lockedBenchmark={lockedBenchmark}
                conversationOnly={chatEndpoint}
                onPair={pair}
                onOtherWorld={onOtherWorld}
              />
            )}
            {block?.kind === "text" && (
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                {block.text}
              </Typography>
            )}
            {agent && block?.kind === "adapting" && (
              <AdaptProgress
                agentName={agent.name}
                steps={adaptStepsOf(reading)}
                onRetry={retry}
              />
            )}
            {block?.kind === "error" && (
              <Alert
                severity="error"
                sx={{ ...T12 }}
                action={
                  <Button
                    variant="outlined"
                    size="small"
                    color="inherit"
                    onClick={() => retry()}
                  >
                    Retry
                  </Button>
                }
              >
                {block.message}
              </Alert>
            )}
            <AdoptReview world={world} suite={suite} version={version} />
            {starting.isError && (
              <Alert severity="error" sx={{ ...T12 }}>
                {errorMessage(starting.error)}
              </Alert>
            )}
          </Stack>
          <Stack
            data-testid="ready-use-footer"
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "stretch", sm: "center" }}
            justifyContent={{ sm: "space-between" }}
            spacing={1.5}
            useFlexGap
            sx={cardFooterSx}
          >
            <SuiteChoice
              world={world}
              suite={suite}
              disabled={submitting}
              onChange={setSuiteId}
            />
            <Stack
              data-testid="ready-use-footer-actions"
              direction={{ xs: "column", sm: "row" }}
              spacing={1}
              alignItems={{ xs: "stretch", sm: "center" }}
              useFlexGap
              sx={{
                flexShrink: { sm: 0 },
                "& > span": {
                  display: "flex",
                  width: { xs: "100%", sm: "auto" },
                },
              }}
            >
              <StartButtons
                lockedBenchmark={lockedBenchmark}
                waiting={!fit || !counted || Boolean(block) || submitting}
                rules={rules}
                onStart={start}
              />
            </Stack>
          </Stack>
        </StartCard>
      </Box>
    </>
  );
}
