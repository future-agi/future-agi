import React from "react";
import { runLedgerLine } from "src/sections/common/Runs/runLedger";
import PropTypes from "prop-types";
import { LinearProgress, Stack, Typography } from "@mui/material";
import RunStatusChip, {
  ETA_MIN_DONE,
  shortEta,
} from "src/sections/common/Runs/RunStatusChip";
import useRunActions from "src/sections/common/Runs/useRunActions";
import {
  getRunStatus,
  runProgressOf,
} from "src/sections/common/Runs/runStatus";
import { canResumeRun } from "src/sections/common/Runs/runResume";
import {
  missingScoresOf,
  missingScoresText,
} from "src/sections/experiment-detail/results/evalFailureShare";
import { HeldRunAction } from "src/sections/common/ExperimentRunControl/RunControlHeld";
import { otherRunsGoing } from "src/sections/common/ExperimentRunControl/runControlAvailability";
import { mostActiveRun } from "./leaderboardModel";
import PlaybackTag from "src/sections/common/Runs/PlaybackTag";
import { useCell } from "./cellContext";
import { canRunOf } from "./leaderboardAccess";

// The chip's own hover-revealed actions row, for the held Stop / Resume.
const HOVER_ACTIONS = {
  minWidth: 0,
  "& .run-status-actions": { opacity: 0, transition: "opacity 120ms" },
  "&:hover .run-status-actions, &:focus-within .run-status-actions": {
    opacity: 1,
  },
};

function RunStatusWithActions({ run, canEdit, othersGoing }) {
  const actions = useRunActions(run);
  const info = getRunStatus(run);
  // Run control off: the hover Resume stays where it was, disabled, with the
  // reason. The hover Stop is held the same way only while other runs of
  // the experiment are going; alone, it stops the run (the row menu's Stop).
  if (canEdit && actions.runControlOff && (!info.active || othersGoing)) {
    const prog = runProgressOf(run);
    const stop = info.active;
    const resume =
      info.key === "Cancelled" && prog.left > 0 && canResumeRun(run);
    return (
      <Stack direction="row" alignItems="center" gap={1} sx={HOVER_ACTIONS}>
        <RunStatusChip run={run} compact />
        {(stop || resume) && (
          <Stack direction="row" gap={0.5} className="run-status-actions">
            {stop && (
              <HeldRunAction
                label="Stop run"
                icon="solar:stop-linear"
                color="error.main"
                reason={actions.held.notAlone}
              />
            )}
            {resume && (
              <HeldRunAction
                label={`Resume · ${prog.left} left`}
                icon="solar:play-linear"
                reason={actions.held.resume}
              />
            )}
          </Stack>
        )}
      </Stack>
    );
  }
  return (
    <RunStatusChip
      run={run}
      compact
      actions={
        canEdit
          ? {
              onStop: actions.stopInList,
              onResume: actions.resume,
              busy: actions.pending,
            }
          : undefined
      }
    />
  );
}

RunStatusWithActions.propTypes = {
  run: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
  /** The list shows another run of this run's experiment going. */
  othersGoing: PropTypes.bool,
};

/**
 * Critic r3 #3: progress sits UNDER the chip (bar + `14/48 · ~2 min left`),
 * so the column never clips it at 1280 / 1440. The bar shrinks first, then
 * the ETA ellipsises (the chip's tooltip carries it in full); the count
 * never cuts.
 */
export function RunProgressLine({ run }) {
  const info = getRunStatus(run);
  const prog = runProgressOf(run);
  const show =
    prog.total > 0 &&
    (info.active || info.waiting || prog.finished < prog.total);
  if (!show) return null;
  const eta =
    info.active && prog.done >= ETA_MIN_DONE ? shortEta(prog.eta_s) : null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      data-testid="run-progress-line"
      sx={{ minWidth: 0, maxWidth: "100%", height: 16 }}
    >
      <LinearProgress
        variant="determinate"
        value={prog.pct}
        color={info.key === "Cancelled" ? "inherit" : "primary"}
        // L2 G2 (a11y #8b): named, with the count as its value text.
        aria-label={`Run ${run?.label ?? ""} progress`.replace(/\s+/g, " ")}
        aria-valuetext={`${prog.finished} of ${prog.total} scored`}
        sx={{
          flex: "0 1 60px",
          minWidth: 24,
          height: 4,
          borderRadius: 2,
          bgcolor: "action.hover",
          color: "text.disabled",
        }}
      />
      <Stack direction="row" gap={0.5} sx={{ minWidth: 0 }}>
        <Typography
          typography="s3"
          color="text.secondary"
          // W1-6: the one ledger line of the run on hover.
          title={runLedgerLine(run) || undefined}
          data-testid="run-progress-count"
          sx={{
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
            flexShrink: 0,
          }}
        >
          {`${prog.finished}/${prog.total}`}
        </Typography>
        {eta && (
          <Typography
            typography="s3"
            color="text.secondary"
            noWrap
            sx={{ minWidth: 0 }}
          >
            {`· ${eta}`}
          </Typography>
        )}
        {/* L2 G2 (S2): the clock plays back faster than real time. */}
        {info.active ? <PlaybackTag run={run} /> : null}
      </Stack>
    </Stack>
  );
}

RunProgressLine.propTypes = { run: PropTypes.object.isRequired };

/**
 * Status column: the run's chip (hover Stop / Resume, full ETA in
 * its tooltip) with live progress under it (`10/48 · ~2 min left`). A group
 * row shows its most active run's state and how many runs share it.
 */
const RunStatusCell = (params) => {
  const { node, data, context } = useCell(params);
  if (node.group) {
    const runs = (node.allLeafChildren ?? [])
      .map((n) => n.data)
      .filter(Boolean);
    const lead = mostActiveRun(runs);
    if (!lead) return null;
    const key = getRunStatus(lead).key;
    const same = runs.filter((r) => getRunStatus(r).key === key).length;
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ height: "100%" }}
      >
        <RunStatusChip run={lead} compact />
        {runs.length > 1 && same < runs.length && (
          <Typography typography="s3" color="text.secondary" noWrap>
            {`${same} of ${runs.length}`}
          </Typography>
        )}
      </Stack>
    );
  }
  if (!data) return null;
  const missing = missingScoresText(missingScoresOf([data]));
  return (
    <Stack
      justifyContent="center"
      gap={0.5}
      // AG Grid gives cells the row's line height (39 px); reset it so the
      // chip line stays 20 px and the progress line fits under it.
      sx={{ height: "100%", minWidth: 0, width: "100%", lineHeight: "18px" }}
    >
      {node.rowPinned ? (
        <RunStatusChip run={data} compact />
      ) : (
        // L7c g5 (access:ws-level): Stop / Resume start or end runs, so
        // they need the run permission (Edit + run), not edit alone.
        <RunStatusWithActions
          run={data}
          canEdit={canRunOf(context)}
          othersGoing={otherRunsGoing(context.allRuns, data)}
        />
      )}
      {missing ? (
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          data-testid="run-missing-scores"
        >
          {missing}
        </Typography>
      ) : (
        !node.rowPinned && <RunProgressLine run={data} />
      )}
    </Stack>
  );
};

RunStatusCell.propTypes = {
  node: PropTypes.object,
  data: PropTypes.object,
  context: PropTypes.object,
};

export default RunStatusCell;
