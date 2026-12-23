import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { ReleaseNotes, ReleaseTools } from "./ReleaseDetail";
import { PairedBars } from "./ChipPopover";
import InteractionGrid from "./InteractionGrid";
import LaneDetail from "./LaneDetail";
import ToolSpeedProof from "./ToolSpeedProof";
import { laneDetail } from "./markedDetail";
import { flashSx, useLeadFocus } from "./leadFocus";
import {
  LANE_ICON,
  STATE,
  STATE_WORD,
  eventById,
  gridIsWhole,
  sourceTip,
  toolProofOf,
} from "./whyApi";

// The changes that were checked and are not the cause, one quiet line per
// lane as the strip shows them: the change's icon, its name and "Not it",
// then the changes that landed after it started, "Came after". The name's
// tooltip says which source it came from and when it landed. The rest opens
// from the name: for one that came after, the reason and a release's notes;
// and the proof, both groups on the same days, greyed, with the full names,
// ranges and how many traces each had in the bars' tooltip, the balance
// check, and for one ruled out the grid of both groups by the other lane. A
// tool change ruled out shows its speed per hour, and the sessions that held
// meanwhile.

// The design system's focus ring.
const focusRing = {
  "&.Mui-focusVisible, &:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

function RuledOutRow({
  row,
  unit,
  lowerWorse,
  result,
  focus = null,
  measure = "",
  noun = "traces",
}) {
  const [open, setOpen] = useState(false);
  const proofId = useId();
  const proof = Boolean(row.comparison);
  const grid = row.grid ?? null;
  const notes = row.notes ?? [];
  const tools = row.tools ?? null;
  const toolCount = (tools?.added?.length ?? 0) + (tools?.removed?.length ?? 0);
  // A gateway's rule or a knowledge-base document, as marked.
  const detail = laneDetail(eventById(result, row.eventId));
  // One that came after keeps to when it landed, as its chip does.
  const toolProof =
    row.lane === "tool" && row.state !== STATE.AFTER
      ? toolProofOf(result, row.eventId, measure)
      : null;
  // The design's reason for a tool the held group rules out, else the
  // row's own; the proof's caption then only names the held level.
  const reason = toolProof?.held ? toolProof.held.reason : row.reason;
  const expandable =
    proof ||
    Boolean(grid) ||
    Boolean(row.reason) ||
    notes.length > 0 ||
    toolCount > 0 ||
    Boolean(detail) ||
    Boolean(toolProof);
  const { ref, flash } = useLeadFocus(
    focus,
    row.eventId ? [row.eventId] : [],
    setOpen,
    expandable,
  );
  const word = STATE_WORD[row.state] ?? STATE_WORD[STATE.NOT_IT];
  const tip = sourceTip([row.lane], row.at);
  const content = (
    <>
      <Typography
        variant="s1"
        component="span"
        noWrap
        sx={{ color: "text.secondary", minWidth: 0 }}
      >
        {row.label}
      </Typography>
      <Typography
        variant="s3"
        component="span"
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      >
        {word}
      </Typography>
    </>
  );
  return (
    <Box
      ref={ref}
      data-testid="why-ruled-out-row"
      data-event={row.eventId ?? undefined}
      data-lane={row.lane}
      data-state={row.state ?? STATE.NOT_IT}
      data-flash={flash ? "true" : undefined}
      sx={flashSx(flash)}
    >
      <Stack direction="row" alignItems="center" gap={1} sx={{ minHeight: 32 }}>
        <Iconify
          icon={LANE_ICON[row.lane] ?? "solar:info-circle-linear"}
          width={13}
          aria-hidden
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        />
        <Tooltip
          title={tip}
          describeChild
          disableHoverListener={!tip}
          disableFocusListener={!tip}
          arrow
        >
          {expandable ? (
            <ButtonBase
              aria-expanded={open}
              aria-controls={open ? proofId : undefined}
              aria-label={`${row.label}, ${word}`}
              data-testid="why-ruled-out-name"
              onClick={() => setOpen((value) => !value)}
              sx={{
                gap: 1,
                minWidth: 0,
                px: 0.5,
                mx: -0.5,
                borderRadius: "4px",
                "&:hover": { bgcolor: "action.hover" },
                ...focusRing,
              }}
            >
              {content}
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={13}
                aria-hidden
                sx={{
                  color: "text.tertiary",
                  flexShrink: 0,
                  transform: open ? "rotate(180deg)" : "none",
                }}
              />
            </ButtonBase>
          ) : (
            <Box
              component="span"
              tabIndex={tip ? 0 : undefined}
              data-testid="why-ruled-out-name"
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
                borderRadius: "4px",
                ...focusRing,
              }}
            >
              {content}
            </Box>
          )}
        </Tooltip>
      </Stack>
      {expandable && open && (
        <Box id={proofId} sx={{ pl: 2.75, pb: 1 }} data-testid="why-proof">
          {reason && (
            <Typography
              variant="s1"
              component="p"
              data-testid="why-ruled-out-reason"
              sx={{
                color: "text.secondary",
                mb: proof || notes.length || toolProof ? 0.5 : 0,
              }}
            >
              {reason}
            </Typography>
          )}
          {notes.length > 0 && (
            <Box sx={{ mb: proof || toolProof || toolCount ? 0.5 : 0 }}>
              <ReleaseNotes notes={notes} />
            </Box>
          )}
          {toolCount > 0 && (
            <Box sx={{ mb: proof || toolProof ? 0.5 : 0 }}>
              <ReleaseTools tools={tools} />
            </Box>
          )}
          {detail && (
            <Box sx={{ mb: proof || toolProof ? 0.5 : 0 }}>
              <LaneDetail detail={detail} noun={noun} />
            </Box>
          )}
          {/* One proof: a whole grid already holds both groups. The design
              puts nothing between the reason and the bars; the gaps and
              the balance check stay in the change's own popover. */}
          {proof && !gridIsWhole(grid) && (
            <PairedBars
              lane={row.lane}
              label={row.label}
              comparison={row.comparison}
              unit={unit}
              muted
              compact
              noun={noun}
            />
          )}
          {grid && (
            <Box sx={{ mt: proof && !gridIsWhole(grid) ? 1 : 0 }}>
              <InteractionGrid
                grid={grid}
                unit={unit}
                lowerWorse={lowerWorse}
                measure={measure}
                noun={noun}
              />
            </Box>
          )}
          {toolProof && (
            <Box sx={{ mt: proof ? 1 : 0 }}>
              <ToolSpeedProof proof={toolProof} />
            </Box>
          )}
        </Box>
      )}
    </Box>
  );
}

RuledOutRow.propTypes = {
  row: PropTypes.object.isRequired,
  unit: PropTypes.string,
  lowerWorse: PropTypes.bool,
  result: PropTypes.object,
  focus: PropTypes.object,
  measure: PropTypes.string,
  noun: PropTypes.string,
};

export default function RuledOut({
  rows,
  unit = "",
  lowerWorse = null,
  result = null,
  focus = null,
  measure = "",
  noun = "traces",
}) {
  if (!rows.length) return null;
  return (
    <Box data-testid="why-ruled-out" sx={{ mt: 2 }}>
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        {`Checked, not the cause · ${rows.length}`}
      </Typography>
      {rows.map((row) => (
        <RuledOutRow
          key={row.lane}
          row={row}
          unit={unit}
          lowerWorse={lowerWorse}
          result={result}
          focus={focus}
          measure={measure}
          noun={noun}
        />
      ))}
    </Box>
  );
}

RuledOut.propTypes = {
  /** ruledOutRows(result, sources). */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      lane: PropTypes.string.isRequired,
      state: PropTypes.oneOf([STATE.NOT_IT, STATE.AFTER]),
      label: PropTypes.string.isRequired,
      at: PropTypes.string,
      comparison: PropTypes.object,
      grid: PropTypes.object,
      reason: PropTypes.string,
      notes: PropTypes.array,
      tools: PropTypes.object,
    }),
  ).isRequired,
  unit: PropTypes.string,
  /** lowerIsWorse(request): which side of the measure is worse, if any. */
  lowerWorse: PropTypes.bool,
  /**
   * The explanation's snapshot, for a tool change's proof and a gateway's
   * rule or a knowledge-base document.
   */
  result: PropTypes.object,
  /**
   * `{ eventId, n }`: the change a strip chip was double-clicked on; its
   * row opens, scrolls into view and is highlighted.
   */
  focus: PropTypes.shape({ eventId: PropTypes.string, n: PropTypes.number }),
  /** gridMeasure(explanation): the measure a proof grid's title names. */
  measure: PropTypes.string,
  /** What the groups' counts count: "traces", or a topic's "sessions". */
  noun: PropTypes.string,
};
