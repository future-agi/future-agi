import { useEffect } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";

import StatusBadge from "src/components/status-badge/StatusBadge";
import { useCallDetail } from "src/api/simulate-environments/runDetail";
import SideDrawer from "../../../components/SideDrawer";
import ChatTranscriptPane from "../detail/ChatTranscriptPane";
import { NavArrow } from "../detail/ChatCallDrawer";
import TrialPicker from "../detail/TrialPicker";
import { runOutcome } from "../detail/trace/traceTable.constants";
import { COMPARE_COPY } from "../../workspace.constants";
import { RunDot } from "./compareCells";
import CompareVoiceColumn from "./CompareVoiceColumn";
import { isVoiceCall } from "../detail/callRouting";

function CallTranscript({ callId }) {
  const { callDetail, isLoading } = useCallDetail(callId);
  if (isLoading)
    return (
      <Stack alignItems="center" sx={{ py: 4 }}>
        <CircularProgress size={18} />
      </Stack>
    );
  return (
    <ChatTranscriptPane
      turns={callDetail?.turns ?? []}
      customerName={callDetail?.persona}
      participants={callDetail?.participants || []}
      hasCustomer={callDetail?.hasCustomer}
    />
  );
}
CallTranscript.propTypes = { callId: PropTypes.string.isRequired };

function CallColumn({
  run,
  task,
  emptyText = COMPARE_COPY.notRun,
  onOpenCall,
}) {
  const outcome = task ? runOutcome(task.status) : null;
  return (
    <Stack
      sx={{
        flex: "1 0 360px",
        minWidth: 360,
        minHeight: 0,
        borderRight: "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <RunDot ordinal={run.ordinal} colorIndex={run.colorIndex} />
        <Typography
          noWrap
          sx={{ typography: "s2", fontWeight: "fontWeightMedium", minWidth: 0 }}
        >
          {run.ordinal != null && `${COMPARE_COPY.run(run.ordinal)} · `}
          {COMPARE_COPY.runLabel(run.agentLabel, run.environmentLabel)}
          {task?.trialIndex ? ` · ${COMPARE_COPY.trial(task.trialIndex)}` : ""}
        </Typography>
        {run.isBaseline && (
          <Typography
            sx={{ typography: "s3", color: "primary.main", flexShrink: 0 }}
          >
            {COMPARE_COPY.baselineTag}
          </Typography>
        )}
        {outcome && (
          <StatusBadge
            status={task.status}
            label={outcome.label}
            role={outcome.role}
            variant="dot"
          />
        )}
        {task && (
          <Button
            size="small"
            onClick={() => onOpenCall(task, run)}
            sx={{ ml: "auto", flexShrink: 0 }}
          >
            {COMPARE_COPY.openCall}
          </Button>
        )}
      </Stack>
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          display: "flex",
          flexDirection: "column",
        }}
      >
        {task && isVoiceCall(task, run.agentType) ? (
          <CompareVoiceColumn callId={task.id} />
        ) : task ? (
          <CallTranscript callId={task.id} />
        ) : (
          <Typography sx={{ typography: "s2", color: "text.disabled", p: 2 }}>
            {emptyText}
          </Typography>
        )}
      </Box>
    </Stack>
  );
}
CallColumn.propTypes = {
  run: PropTypes.object.isRequired,
  task: PropTypes.object,
  emptyText: PropTypes.string,
  onOpenCall: PropTypes.func.isRequired,
};

// A scenario's calls across the compared runs, side by side: one column per
// run, each with its transcript. The trial picker switches every column to
// that trial; the arrows step to the scenario above or below. Open call hands
// one call to the run detail's call drawer.
export default function CompareRowDrawer({
  row,
  runs,
  trialIndex = null,
  onPickTrial,
  hasPrev = false,
  hasNext = false,
  onPrev,
  onNext,
  onClose,
  onOpenCall,
}) {
  const trials = row?.trials?.length > 1 ? row.trials : null;
  const trial = trials
    ? trials.find((one) => one.trialIndex === trialIndex) ?? trials[0]
    : null;
  const calls = trial?.calls ?? row?.calls ?? {};
  const columns = runs.map((run) => {
    const ran = row?.results?.[run.id];
    return {
      run,
      task: calls[run.id]?.[0] ?? null,
      // It ran the scenario, just fewer trials than the one picked.
      emptyText:
        trial && ran?.trialsRun && ran.result !== "not_run"
          ? COMPARE_COPY.ranTrials(ran.trialsRun)
          : COMPARE_COPY.notRun,
    };
  });
  const title =
    columns.find(({ task }) => task)?.task.sourceScenario ||
    row?.scenario ||
    row?.scenarioKey;

  useEffect(() => {
    if (!row) return undefined;
    const onKeyDown = (e) => {
      const tag = e.target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || e.target?.isContentEditable)
        return;
      if (e.key === "ArrowDown" && hasNext) {
        e.preventDefault();
        onNext?.();
      } else if (e.key === "ArrowUp" && hasPrev) {
        e.preventDefault();
        onPrev?.();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [row, hasNext, hasPrev, onNext, onPrev]);
  return (
    <SideDrawer open={!!row} onClose={onClose} width="92vw">
      {row && (
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              px: 2.5,
              py: 1.5,
              pr: 6,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Typography noWrap title={title} sx={{ typography: "m3" }}>
                {title}
              </Typography>
              <Typography
                noWrap
                sx={{ typography: "s3", color: "text.subtitle" }}
              >
                {[COMPARE_COPY.comparingRuns(runs.length), row.useCase]
                  .filter(Boolean)
                  .join(" · ")}
              </Typography>
            </Box>
            {trials && (
              <TrialPicker
                trials={trials.map((one) => ({
                  id: String(one.trialIndex),
                  trialIndex: one.trialIndex,
                }))}
                currentId={String(trial.trialIndex)}
                onPick={(id) => onPickTrial?.(Number(id))}
              />
            )}
            {(onPrev || onNext) && (
              <Stack direction="row" spacing={0.5} sx={{ flexShrink: 0 }}>
                <NavArrow
                  icon="solar:alt-arrow-up-linear"
                  label={COMPARE_COPY.prevScenario}
                  onClick={onPrev}
                  disabled={!hasPrev}
                />
                <NavArrow
                  icon="solar:alt-arrow-down-linear"
                  label={COMPARE_COPY.nextScenario}
                  onClick={onNext}
                  disabled={!hasNext}
                />
              </Stack>
            )}
          </Stack>
          <Stack
            direction="row"
            sx={{ flex: 1, minHeight: 0, overflowX: "auto" }}
          >
            {columns.map(({ run, task, emptyText }) => (
              <CallColumn
                key={run.id}
                run={run}
                task={task}
                emptyText={emptyText}
                onOpenCall={onOpenCall}
              />
            ))}
          </Stack>
        </Stack>
      )}
    </SideDrawer>
  );
}
CompareRowDrawer.propTypes = {
  row: PropTypes.object,
  runs: PropTypes.array.isRequired,
  trialIndex: PropTypes.number,
  onPickTrial: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  onOpenCall: PropTypes.func.isRequired,
};
