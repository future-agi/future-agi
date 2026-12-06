import PropTypes from "prop-types";
import { useEffect, useRef } from "react";
import { useMutation } from "@tanstack/react-query";
import {
  Box,
  Button,
  CircularProgress,
  Fade,
  Stack,
  Typography,
} from "@mui/material";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  approveHarnessAdaptation,
  useHarnessAdaptationDesign,
} from "src/api/harness/releases";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { BTN_SX, T12 } from "../../buildDrawer/drawerStyles";
import {
  AgentCard,
  CaseList,
  ReviewSkeleton,
  RuleList,
  StatusCard,
  ToolList,
} from "./ConnectReviewParts";

// What the status card says at each step of a connect in place.
function statusOf({ state, agent, envName, measurable, total, failure }) {
  switch (state) {
    case "awaiting_approval":
      return {
        icon: "solar:check-circle-bold",
        tone: "status.success.fg",
        title: "Ready to connect",
        text: `${measurable} of ${total} cases can be measured.`,
      };
    case "building":
    case "ready":
      return {
        busy: true,
        title: `Connecting ${agent} to ${envName}`,
        text: "Wiring its tools into this environment.",
      };
    case "failed":
      return {
        icon: "solar:danger-circle-bold",
        tone: "error.main",
        title: `Couldn't connect ${agent}`,
        text:
          failure?.person_message ||
          failure?.message ||
          "The connect stopped before it finished.",
      };
    default:
      return {
        busy: true,
        title: total
          ? `Checking ${agent} on ${total} cases`
          : `Checking ${agent}`,
        text: "This takes a minute or two.",
      };
  }
}

/**
 * The connect in place after Use X here, inside the connect drawer: the backend checks the
 * pairing on every case, the person reads what will be wired and connects (approves), and the
 * agent is composed onto this same environment.
 */
export default function ConnectReview({
  jobId,
  agent,
  envId,
  envName,
  onBack,
  onApproved,
  onConnected,
}) {
  const reduce = usePrefersReducedMotion();
  const agentName = agent.name;
  const designQuery = useHarnessAdaptationDesign(jobId);
  const design = designQuery.data;
  const approve = useMutation({
    mutationFn: () => approveHarnessAdaptation(jobId),
    onSuccess: () => {
      onApproved();
      designQuery.refetch();
    },
    meta: { errorHandled: true },
  });
  const state =
    approve.isSuccess && design?.state === "awaiting_approval"
      ? "building"
      : design?.state;
  // Composed onto another environment, or onto none, isn't this connect's ending.
  const landedElsewhere = state === "ready" && design.composition_id !== envId;
  const connected = state === "ready" && !landedElsewhere;
  const done = useRef(false);
  useEffect(() => {
    if (connected && !done.current) {
      done.current = true;
      onConnected();
    }
  }, [connected, onConnected]);

  const total = design?.scenarios?.length ?? 0;
  const unmeasured = design
    ? design.check?.unscorable
      ? design.check.unscorable.map((one) => one.scenario_key)
      : design.fit.unmeasured.map((one) => one.key)
    : [];
  const status = statusOf({
    state: landedElsewhere ? "failed" : state,
    agent: agentName,
    envName,
    measurable: total - unmeasured.length,
    total,
    failure: landedElsewhere
      ? { message: "It finished without connecting to this environment." }
      : design?.failure,
  });
  const conflicts = design?.conflicts?.conflicts || [];
  const failed = status.icon === "solar:danger-circle-bold";
  const approving =
    approve.isPending || state === "building" || state === "ready";

  return (
    <Stack sx={{ flex: 1, minHeight: 0 }}>
      <Stack
        spacing={2}
        sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
      >
        <AgentCard agent={agent} version={design?.agent?.version} />
        <Fade key={status.title} in appear timeout={reduce ? 0 : undefined}>
          <Box>
            <StatusCard status={status} />
          </Box>
        </Fade>
        {designQuery.isError && !design ? (
          <Typography role="alert" sx={{ ...T12, color: "error.main" }}>
            {errorMessage(designQuery.error)}
          </Typography>
        ) : !design ? (
          <ReviewSkeleton />
        ) : (
          !failed && (
            <>
              <ToolList
                rows={design.fit.rows}
                tools={design.world?.tools || []}
                extras={design.fit.platform_actions || []}
                agent={agentName}
              />
              <RuleList
                rules={design.world?.rules || []}
                conflicts={conflicts}
                agent={agentName}
              />
              <CaseList
                scenarios={design.scenarios || []}
                unmeasured={unmeasured}
              />
            </>
          )
        )}
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        spacing={1}
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        {approve.isError && (
          <Typography
            role="alert"
            sx={{ ...T12, flex: 1, color: "error.main" }}
          >
            {errorMessage(approve.error)}
          </Typography>
        )}
        <Button
          size="small"
          onClick={onBack}
          disabled={approving && !failed}
          sx={{ ...BTN_SX, color: "text.secondary" }}
        >
          {failed ? "Pick another agent" : "Back"}
        </Button>
        {!failed && (
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={state !== "awaiting_approval" || approving}
            onClick={() => approve.mutate()}
            startIcon={
              approving ? <CircularProgress size={14} color="inherit" /> : null
            }
            sx={BTN_SX}
          >
            {approving ? "Connecting" : `Connect ${agentName}`}
          </Button>
        )}
      </Stack>
    </Stack>
  );
}
ConnectReview.propTypes = {
  jobId: PropTypes.string.isRequired,
  // The picked agent as the list maps it: name, description, source, modality.
  agent: PropTypes.object.isRequired,
  envId: PropTypes.string.isRequired,
  envName: PropTypes.string.isRequired,
  // Leaves the connect for the agent list; a connect not yet approved is stopped.
  onBack: PropTypes.func.isRequired,
  // Once approved the connect carries on with the drawer closed.
  onApproved: PropTypes.func.isRequired,
  onConnected: PropTypes.func.isRequired,
};
