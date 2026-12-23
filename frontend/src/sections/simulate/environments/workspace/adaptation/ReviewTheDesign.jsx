import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import EmptyContent from "src/components/empty-content";
import { statusColors } from "src/utils/runStatus";
import StatusBadge from "src/components/status-badge";
import { ConfirmDialog } from "src/components/custom-dialog";
import { paths } from "src/routes/paths";
import {
  approveHarnessAdaptation,
  createHarnessAdaptation,
  harnessAdaptationDesignKey,
  useHarnessAdaptationDesign,
} from "src/api/harness/releases";
import { cancelHarnessJob } from "src/api/harness/harness";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import {
  errorMessage,
  terminalStages,
} from "src/pages/dashboard/harness/harnessShared";
import ChatSplitPane from "../../components/ChatSplitPane";
import BuilderConsole from "../../buildEnvironment/console/BuilderConsole";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

const plural = (n, word) =>
  `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
const humanized = (id) =>
  id.replace(/_/g, " ").replace(/^./, (first) => first.toUpperCase());

const FROM_WORLD = "From the ready world";
const RECOVERY_ENDINGS = {
  adaptation_revision_requested: "Ready to revise the mapping or agent",
  adaptation_declined: "Adaptation cancelled",
};
// Ended because the person cancelled it: a stop, not a failure.
const CANCEL_ENDINGS = new Set(["adaptation_declined"]);
const cancelledDesign = (design) =>
  design?.state === "failed" && CANCEL_ENDINGS.has(design.failure?.code);
// A case named only by its key reads as words ("a-deleted-policy" → "A deleted policy").
const readable = (title) =>
  /\s/.test(title) ? title : humanized(title.replace(/-/g, "_"));

function BriefRow({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{ px: 1.5, py: 1, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          width: 120,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Box sx={{ typography: "s1", minWidth: 0, flex: 1 }}>{children}</Box>
    </Stack>
  );
}
BriefRow.propTypes = { label: PropTypes.string, children: PropTypes.node };

/* One section of the design: a collapsed row with its count, its lines underneath. */
function PlanRow({ label, count, note, children }) {
  const [open, setOpen] = useState(false);
  return (
    <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
      <ButtonBase
        onClick={() => setOpen((was) => !was)}
        aria-expanded={open}
        sx={{
          width: 1,
          justifyContent: "flex-start",
          gap: 1,
          py: 1.25,
          px: 0.5,
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={13}
          sx={{ color: "text.secondary" }}
        />
        <Typography sx={{ typography: "m3" }}>{label}</Typography>
        <Typography sx={{ typography: "m3", color: "text.secondary" }}>
          {count}
        </Typography>
        {note && (
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {note}
          </Typography>
        )}
      </ButtonBase>
      <Collapse in={open} unmountOnExit>
        <Stack spacing={0.75} sx={{ pl: 3.5, pr: 0.5, pb: 1.5 }}>
          {count === 0 ? (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {`No ${label.toLowerCase()} in this design.`}
            </Typography>
          ) : (
            children
          )}
        </Stack>
      </Collapse>
    </Box>
  );
}
PlanRow.propTypes = {
  label: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  note: PropTypes.string,
  children: PropTypes.node,
};

/* A line of the design, and where it comes from. */
function PlanLine({ children, source = FROM_WORLD, tone }) {
  return (
    <Stack direction="row" spacing={2} alignItems="baseline">
      <Box sx={{ typography: "s1", flex: 1, minWidth: 0, color: tone }}>
        {children}
      </Box>
      {source && (
        <Typography
          sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
        >
          {source}
        </Typography>
      )}
    </Stack>
  );
}
PlanLine.propTypes = {
  children: PropTypes.node,
  source: PropTypes.string,
  tone: PropTypes.string,
};

const mono = { fontFamily: "monospace" };

function Design({
  automatic = false,
  design,
  notMade,
  onApprove,
  approving,
  canEdit,
  onRevise,
  revising,
  onRetry,
}) {
  const { world, agent, fit, check } = design;
  const tables = Object.entries(world.records).filter(([, n]) => n > 0);
  const conflicts = design.conflicts.conflicts;
  const conflictOf = Object.fromEntries(
    conflicts.map((one) => [one.rule, one]),
  );
  // Once every case is checked its findings are the truth; until then, the pairing's count.
  const unmeasured = new Set(
    check?.unscorable
      ? check.unscorable.map((one) => one.scenario_key)
      : fit.unmeasured.map((one) => one.key),
  );
  const steps = Object.fromEntries(
    (check?.mapped || []).map((one) => [one.agent_tool, one.steps]),
  );
  const measurable = design.scenarios.length - unmeasured.size;
  const approvable = design.state === "awaiting_approval";
  const tip =
    design.state === "checking"
      ? "Checking the mapping on every case. Approve once it's done."
      : notMade;
  return (
    <Box sx={{ height: 1, overflowY: "auto", px: 3, py: 2.5 }}>
      <Stack direction="row" alignItems="flex-start" spacing={2} sx={{ mb: 2 }}>
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "m1" }}>
            {automatic ? "Adaptation" : "Review the design"}
          </Typography>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {`${plural(tables.length, "record")} · ${plural(world.tools.length, "tool")} · ${plural(world.rules.length, "rule")} · ${plural(design.scenarios.length, "scenario")}. ${automatic ? "Adaptation and scenario execution proceed automatically. You can return to the run at any time." : "Nothing is built until you approve."}`}
          </Typography>
        </Box>
        {!automatic && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.approve}>
            <Tooltip arrow title={canEdit ? tip : ""}>
              <span>
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  disabled={!approvable || approving || !canEdit}
                  onClick={onApprove}
                  startIcon={
                    <Iconify icon="solar:check-circle-linear" width={14} />
                  }
                >
                  {design.state === "building" || approving
                    ? "Building…"
                    : "Approve and build"}
                </Button>
              </span>
            </Tooltip>
          </ViewerLock>
        )}
      </Stack>

      {design.recovery && (
        <Box
          sx={{
            mb: 2,
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Typography sx={{ typography: "m2" }}>
            The adaptation needs your input
          </Typography>
          <Typography sx={{ typography: "s1", my: 1 }}>
            {design.recovery.reason}
          </Typography>
          <Typography sx={{ typography: "s1", mb: 1 }}>
            {design.recovery.proof_checked === false
              ? "This binding has no completed proof yet."
              : `${design.recovery.proved || 0} proved · ${design.recovery.failed?.length || 0} failed · ${design.recovery.unscorable || 0} outside this agent's tool scope`}
          </Typography>
          {(design.recovery.failed || []).map((one) => (
            <Typography key={one.scenario_key} sx={{ typography: "s1", mb: 1 }}>
              {`${readable(one.scenario_key)}: ${one.reason}`}
            </Typography>
          ))}
          <Typography sx={{ typography: "s1" }}>
            {automatic
              ? "Return to the run to check its progress or failure details."
              : "Answer in the chat to allow another repair or cancel. Changing the mapping or agent starts a new adaptation with fresh proof. Failed cases will not be silently excluded."}
          </Typography>
        </Box>
      )}
      {!automatic &&
        (design.recovery || design.state === "failed") &&
        design.ready_environment_id && (
          <Button
            variant="outlined"
            sx={{ mb: 2 }}
            onClick={onRevise}
            disabled={!canEdit || revising}
          >
            Change mapping or agent
          </Button>
        )}
      {cancelledDesign(design) ? (
        <EmptyContent
          icon="solar:stop-circle-linear"
          tone={(theme) => statusColors(theme, "neutral")}
          title="Adaptation cancelled"
          description="No environment was made."
          filled
          sx={{ flexGrow: 0, height: "auto", py: 3, mb: 2 }}
        />
      ) : (
        design.state === "failed" && (
          <ErrorState
            title={
              RECOVERY_ENDINGS[design.failure?.code] || "The adaptation failed"
            }
            detail={design.failure?.message}
            onRetry={design.retry && canEdit ? onRetry : undefined}
            sx={{ mb: 2 }}
          />
        )
      )}
      {notMade && (
        <ErrorState
          title="No environment was made"
          detail={notMade}
          sx={{ mb: 2 }}
        />
      )}

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          mb: 2,
        }}
      >
        <Stack direction="row" sx={{ px: 1.5, py: 1 }}>
          <Typography sx={{ typography: "m3", flex: 1 }}>Brief</Typography>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            What the design is built from
          </Typography>
        </Stack>
        <BriefRow label="Description">
          {world.summary ||
            `${world.title}, with ${agent.name}'s own tools in place of the world's`}
        </BriefRow>
        <BriefRow label="Sources">The ready world</BriefRow>
        <BriefRow label="Channel">
          {world.channel === "voice" ? "Voice" : "Chat"}
        </BriefRow>
        <BriefRow label="Agent">{`${agent.name} · ${agent.version}`}</BriefRow>
      </Box>

      <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
        <PlanRow label="Records" count={tables.length}>
          {tables.map(([table, count]) => (
            <PlanLine key={table}>
              {`${humanized(table)} · ${count.toLocaleString()} seeded`}
            </PlanLine>
          ))}
        </PlanRow>
        <PlanRow label="Tools" count={world.tools.length}>
          {fit.rows.map((row) => (
            <PlanLine key={row.world}>
              <Box component="span" sx={mono}>
                {row.world}
              </Box>
              {" ← "}
              {row.agent ? (
                <Box component="span" sx={mono}>
                  {row.agent}
                  {steps[row.agent] &&
                  steps[row.agent].join(" + ") !== row.world
                    ? ` (${steps[row.agent].join(" + ")})`
                    : ""}
                </Box>
              ) : (
                <Box component="span" sx={{ color: "text.secondary" }}>
                  Not available
                </Box>
              )}
            </PlanLine>
          ))}
        </PlanRow>
        <PlanRow
          label="Rules"
          count={world.rules.length}
          note={design.conflicts.checked ? "" : "Instructions not checked yet"}
        >
          {world.rules.map((rule) => (
            <PlanLine key={rule.id}>
              {rule.text}
              {conflictOf[rule.id] && (
                <Stack
                  direction="row"
                  spacing={0.75}
                  alignItems="flex-start"
                  sx={{ mt: 0.25 }}
                >
                  <Iconify
                    icon="solar:danger-triangle-linear"
                    width={13}
                    sx={{
                      color: "status.warning.fg",
                      flexShrink: 0,
                      mt: "2px",
                    }}
                  />
                  <Typography
                    sx={{ typography: "s1", color: "text.secondary" }}
                  >
                    {`${agent.name}'s instructions say: “${conflictOf[rule.id].agent}”`}
                  </Typography>
                </Stack>
              )}
            </PlanLine>
          ))}
        </PlanRow>
        <PlanRow label="People" count={world.people.length}>
          {world.people.map((name) => (
            <PlanLine key={name}>{name}</PlanLine>
          ))}
        </PlanRow>
        <PlanRow label="Scenarios" count={design.scenarios.length}>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {`${measurable} of ${design.scenarios.length} measurable with ${agent.name}. The rest need a tool it doesn't have; they stay listed, never dropped.`}
          </Typography>
          {design.scenarios.map((one) => (
            <PlanLine
              key={one.key}
              tone={unmeasured.has(one.key) ? "text.secondary" : undefined}
              source={unmeasured.has(one.key) ? "Not measurable" : FROM_WORLD}
            >
              {readable(one.title)}
            </PlanLine>
          ))}
        </PlanRow>
      </Box>
    </Box>
  );
}
Design.propTypes = {
  automatic: PropTypes.bool,
  design: PropTypes.object.isRequired,
  // Why a finished adaptation made no environment, when it made none.
  notMade: PropTypes.string,
  onApprove: PropTypes.func.isRequired,
  approving: PropTypes.bool,
  canEdit: PropTypes.bool,
  onRevise: PropTypes.func,
  revising: PropTypes.bool,
  // Starts a failed adaptation again with the same agent and pairing (`design.retry`).
  onRetry: PropTypes.func,
};

/**
 * Adapt to my agent — the design (env-world-adapt-design). It opens at once: what the
 * adaptation takes from the ready world, the pairing chosen in the drawer and the cases it
 * measures. The builder chat stays open on the left for corrections; nothing is built until
 * Approve and build, which is open once the mapping has been checked on every case.
 */
export default function ReviewTheDesign({
  jobId,
  job,
  chat,
  automatic = false,
}) {
  const navigate = useNavigate();
  const backPath = automatic
    ? paths.dashboard.simulate.environments.workspaceTab(jobId, "runs")
    : paths.dashboard.simulate.environments.root;
  const queryClient = useQueryClient();
  const { canEdit } = useSimulationAccess();
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const designQuery = useHarnessAdaptationDesign(jobId);
  const design = designQuery.data;
  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: harnessAdaptationDesignKey(jobId),
    });
  const approve = useMutation({
    meta: { errorHandled: true },
    mutationFn: () => approveHarnessAdaptation(jobId),
    onSuccess: refresh,
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  const cancel = useMutation({
    meta: { errorHandled: true },
    // The job's cancel takes a reason code, not free text; the default is the user's.
    mutationFn: () => cancelHarnessJob(jobId),
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  const revise = useMutation({
    meta: { errorHandled: true },
    mutationFn: async () => {
      // The existing attempt retains its reviewed pairing and history. Never reuse its proof.
      if (design?.state !== "failed") await cancelHarnessJob(jobId);
    },
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  const retry = useMutation({
    meta: { errorHandled: true },
    // One new adaptation per failed one: pressing Retry again returns the same job.
    mutationFn: () =>
      createHarnessAdaptation({
        ...design.retry,
        idempotency_key: `retry:${jobId}`,
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.list() }),
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  // Navigation belongs to the click, not the mutation: an answer that arrives after the
  // person left must not move them.
  const cancelAndLeave = () =>
    cancel.mutate(undefined, { onSuccess: () => navigate(backPath) });
  const reviseInPicker = () =>
    revise.mutate(undefined, {
      onSuccess: () =>
        navigate(
          `${paths.dashboard.simulate.environments.root}?build=${encodeURIComponent(`world:${design.ready_environment_id}:start`)}`,
        ),
    });
  const retryAndOpen = () => {
    if (retry.isPending) return;
    retry.mutate(undefined, {
      onSuccess: (created) =>
        navigate(
          paths.dashboard.simulate.environments.detail(created.job.job_id),
        ),
    });
  };
  const result = job?.job?.metadata?.adaptation_result;
  // A finished adaptation without an environment (an agent that reaches none of the world's
  // tools) is only recorded, with the reason on its job.
  const notMade =
    design?.state === "ready" && !design.composition_id && result
      ? result.compose?.message || "The adaptation finished without one."
      : "";
  const finished =
    ["ready", "failed"].includes(design?.state) ||
    terminalStages.has(job?.status?.stage);

  const designContent = design ? (
    <Design
      automatic={automatic}
      design={design}
      notMade={notMade}
      onRevise={reviseInPicker}
      onRetry={retryAndOpen}
      revising={revise.isPending}
      onApprove={() => approve.mutate()}
      approving={approve.isPending}
      canEdit={canEdit}
    />
  ) : designQuery.isError ? (
    <ErrorState
      title="Couldn't load the design"
      detail={errorMessage(designQuery.error)}
      onRetry={() => designQuery.refetch()}
      sx={{ m: 3 }}
    />
  ) : (
    <ContentSkeleton rows={6} label="Loading the design" sx={{ m: 3 }} />
  );

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <IconButton
          size="small"
          aria-label={automatic ? "Back to run" : "Back to environments"}
          onClick={() => navigate(backPath)}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={14} />
        </IconButton>
        <Typography noWrap sx={{ typography: "m1", minWidth: 0 }}>
          {design
            ? `${design.world.title} · ${design.agent.name}`
            : "Review the design"}
        </Typography>
        {design &&
          (cancelledDesign(design) ? (
            <StatusBadge status="cancelled" />
          ) : design.recovery || RECOVERY_ENDINGS[design.failure?.code] ? (
            <Typography sx={{ typography: "s1" }}>
              {design.recovery ? "Needs your input" : "Stopped at your request"}
            </Typography>
          ) : (
            <StatusBadge status={notMade ? "completed" : design.state} />
          ))}
        <Box flex={1} />
        {automatic && (
          <Button
            size="small"
            variant="outlined"
            onClick={() => navigate(backPath)}
          >
            Back to run
          </Button>
        )}
        {!automatic && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.cancel}>
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              disabled={finished || cancel.isPending || !canEdit}
              onClick={() => setConfirmingCancel(true)}
              startIcon={<Iconify icon="solar:stop-circle-linear" width={14} />}
            >
              Cancel
            </Button>
          </ViewerLock>
        )}
      </Stack>
      <ConfirmDialog
        open={confirmingCancel}
        onClose={() => setConfirmingCancel(false)}
        title="Stop this adaptation?"
        content="It will be cancelled and no environment will be made. You can adapt again from the ready environment."
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={finished}
            onClick={() => {
              setConfirmingCancel(false);
              cancelAndLeave();
            }}
          >
            Stop adaptation
          </Button>
        }
      />
      <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
        {automatic ? (
          designContent
        ) : (
          <ChatSplitPane
            busy={Boolean(chat.running || chat.inFlight || chat.waiting)}
            chat={({ collapse, open, collapseRef }) => (
              <BuilderConsole
                turns={chat.turns}
                running={chat.running}
                onSend={chat.send}
                onStop={chat.stop}
                canStop={chat.inFlight}
                working={chat.working}
                stopping={chat.stopping}
                frozen={chat.frozen}
                frozenReason={
                  chat.frozen && cancelledDesign(design)
                    ? "Adaptation cancelled, so chat is closed."
                    : chat.frozenReason
                }
                unavailable={Boolean(
                  chat.unavailable || (chat.frozen && cancelledDesign(design)),
                )}
                answerWithOptions={chat.answerWithOptions}
                onCollapse={collapse}
                collapseRef={collapseRef}
                active={open}
              />
            )}
          >
            {designContent}
          </ChatSplitPane>
        )}
      </Box>
    </Box>
  );
}
ReviewTheDesign.propTypes = {
  automatic: PropTypes.bool,
  jobId: PropTypes.string.isRequired,
  // The adaptation's job, as the page polls it.
  job: PropTypes.object,
  // useWorkspaceChat's return: the builder's conversation on this adaptation.
  chat: PropTypes.object.isRequired,
};
