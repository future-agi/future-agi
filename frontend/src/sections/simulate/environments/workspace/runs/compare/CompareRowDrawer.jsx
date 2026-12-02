import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useCallDetail } from "src/api/simulate-environments/runDetail";
import SideDrawer from "../../../components/SideDrawer";
import ChatTranscriptPane from "../detail/ChatTranscriptPane";
import { NavArrow } from "../detail/ChatCallDrawer";
import TrialPicker from "../detail/TrialPicker";
import { COMPARE_COPY } from "../../workspace.constants";
import { RunBadge } from "./compareCells";
import { TranscriptSkeleton } from "./CompareColumnSkeleton";
import CompareVoiceColumn from "./CompareVoiceColumn";
import { isVoiceCall } from "../detail/callRouting";

function CallTranscript({ callId }) {
  const { callDetail, isLoading } = useCallDetail(callId);
  if (isLoading) return <TranscriptSkeleton />;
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

// A call our side broke (the simulated caller or its environment) is no test
// of the agent, so it isn't scored: the column says so and where to fix it.
const SIDE_NOTES = {
  simulator: {
    tag: COMPARE_COPY.simulatorTag,
    title: COMPARE_COPY.simulatorTitle,
    fix: COMPARE_COPY.simulatorFix,
  },
  environment: {
    tag: COMPARE_COPY.environmentTag,
    title: COMPARE_COPY.environmentTitle,
    fix: COMPARE_COPY.environmentFix,
  },
};
const sideNoteOf = (task) => SIDE_NOTES[task?.failureDomain] ?? null;

// The design's purple: dark mode keeps it in primary.darker, not primary.main.
const purple = (theme) =>
  theme.palette.mode === "dark"
    ? theme.palette.primary.darker
    : theme.palette.primary.main;

const noteSx = {
  border: "1px solid",
  borderColor: "primary.light",
  bgcolor: "primary.lighter",
  borderRadius: 1,
  px: 1.5,
  py: 1.25,
};

function SideNote({ note, reason }) {
  return (
    <Stack direction="row" spacing={1} sx={noteSx}>
      <Iconify
        icon="solar:shield-warning-bold"
        width={16}
        sx={{ color: purple, flexShrink: 0, mt: 0.25 }}
      />
      <Stack spacing={0.25} sx={{ minWidth: 0 }}>
        <Typography
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            color: purple,
          }}
        >
          {note.title}
        </Typography>
        {reason && (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {reason}
          </Typography>
        )}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {note.fix}
        </Typography>
      </Stack>
    </Stack>
  );
}
SideNote.propTypes = {
  note: PropTypes.object.isRequired,
  reason: PropTypes.string,
};

function CallColumn({
  run,
  task,
  emptyText = COMPARE_COPY.notRun,
  onOpenCall,
}) {
  const sideNote = sideNoteOf(task);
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
          // Every column's header is as tall, so the lines under them meet.
          height: 52,
          flexShrink: 0,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <RunBadge ordinal={run.ordinal} colorIndex={run.colorIndex} />
        <Typography
          noWrap
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            minWidth: 0,
          }}
        >
          {run.ordinal != null && `${COMPARE_COPY.run(run.ordinal)} · `}
          {COMPARE_COPY.runLabel(run.agentLabel, run.environmentLabel)}
        </Typography>
        {sideNote && (
          <Box
            component="span"
            sx={{
              ml: "auto",
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 0.75,
              py: 0.125,
              borderRadius: 0.75,
              typography: "s3",
              fontWeight: "fontWeightMedium",
              color: purple,
              bgcolor: "primary.lighter",
              flexShrink: 0,
            }}
          >
            <Box
              component="span"
              sx={{
                width: 6,
                height: 6,
                borderRadius: "50%",
                bgcolor: purple,
              }}
            />
            {sideNote.tag}
          </Box>
        )}
        {run.isBaseline && (
          <Box
            component="span"
            sx={{
              ml: sideNote ? 0 : "auto",
              px: 0.75,
              py: 0.125,
              borderRadius: 0.75,
              typography: "s3",
              fontWeight: "fontWeightMedium",
              color: "primary.main",
              bgcolor: "action.selected",
              flexShrink: 0,
            }}
          >
            {COMPARE_COPY.baselineTag}
          </Box>
        )}
        {task && (
          <Button
            size="small"
            onClick={() => onOpenCall(task, run)}
            sx={{ ml: run.isBaseline || sideNote ? 0 : "auto", flexShrink: 0 }}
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
        {sideNote && (
          <Box sx={{ px: 2, pt: 2 }}>
            <SideNote note={sideNote} reason={task.outcomeReason} />
          </Box>
        )}
        {task && isVoiceCall(task, run.agentType) ? (
          <CompareVoiceColumn key={task.id} callId={task.id} />
        ) : task ? (
          <CompareVoiceColumn
            key={task.id}
            callId={task.id}
            transcript={
              // The pane pads its own sides; the column already does.
              <Box sx={{ mx: -2 }}>
                <CallTranscript callId={task.id} />
              </Box>
            }
          />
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
  const [full, setFull] = useState(false);
  const baseline = runs.find((run) => run.isBaseline) ?? runs[0];
  // The call the header names: the first run's that played this trial.
  const first = columns.find(({ task }) => task);
  const callId = first?.task.id ?? null;
  const voice = first ? isVoiceCall(first.task, first.run.agentType) : false;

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
    <SideDrawer open={!!row} onClose={onClose} width={full ? "96vw" : "92vw"}>
      {row && (
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ px: 2, py: 1, pr: 6, minHeight: 44 }}
          >
            <Typography
              noWrap
              sx={{
                typography: "s2",
                fontFamily: "monospace",
                color: "text.secondary",
                minWidth: 0,
              }}
            >
              {`${COMPARE_COPY.callId} : `}
              <Box component="span" sx={{ color: "text.primary" }}>
                {callId ?? "-"}
              </Box>
            </Typography>
            {callId && (
              <CustomTooltip
                show
                arrow
                size="small"
                title={COMPARE_COPY.copyCallId}
              >
                <IconButton
                  size="small"
                  aria-label={COMPARE_COPY.copyCallId}
                  onClick={() => navigator.clipboard?.writeText(callId)}
                >
                  <Iconify icon="solar:copy-linear" width={14} />
                </IconButton>
              </CustomTooltip>
            )}
            <Box flex={1} />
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
            <NavArrow
              icon={
                full
                  ? "solar:minimize-square-linear"
                  : "solar:maximize-square-linear"
              }
              label={full ? COMPARE_COPY.exitFull : COMPARE_COPY.full}
              onClick={() => setFull((v) => !v)}
            />
          </Stack>
          <Stack
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{
              px: 2,
              borderTop: "1px solid",
              borderBottom: "1px solid",
              borderColor: "divider",
              minHeight: 40,
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{
                alignSelf: "stretch",
                color: "primary.main",
                borderBottom: "2px solid",
                borderColor: "primary.main",
                // The underline sits on the line under the bar, as a tab's does.
                mb: "-1px",
                typography: "s2",
                fontWeight: "fontWeightMedium",
                flexShrink: 0,
              }}
            >
              <Iconify
                icon={
                  voice ? "solar:phone-linear" : "solar:chat-round-line-linear"
                }
                width={14}
              />
              <span>{voice ? COMPARE_COPY.voice : COMPARE_COPY.chat}</span>
            </Stack>
            <Typography
              noWrap
              title={title}
              sx={{ typography: "s2", minWidth: 0 }}
            >
              {title}
            </Typography>
          </Stack>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              px: 2,
              minHeight: 44,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon="solar:documents-linear"
              width={15}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography
              sx={{ typography: "s2", fontWeight: "fontWeightMedium", flex: 1 }}
            >
              {COMPARE_COPY.comparingRuns(runs.length)}
            </Typography>
            {trials && (
              <TrialPicker
                trials={trials.map((one) => {
                  // A trial's dot reads the baseline's call for it.
                  const baseCall = one.calls[baseline?.id]?.[0];
                  return {
                    id: String(one.trialIndex),
                    trialIndex: one.trialIndex,
                    status: baseCall?.status,
                    whose: COMPARE_COPY.run(baseline?.ordinal),
                  };
                })}
                currentId={String(trial.trialIndex)}
                onPick={(id) => onPickTrial?.(Number(id))}
              />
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
