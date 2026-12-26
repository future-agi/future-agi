import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Chip,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  CONNECT_WORD,
  LANE_WORD,
  STATE,
  STATE_ORDER,
  STATE_WORD,
  chipName,
  groupSources,
  stateWord,
} from "./whyApi";

// The "Checked" strip: every place the change could come from, one chip per
// lane, grouped by state with the state's word once in front of its group
// ("Cause Prompt  Not it Model  KB Connect  Gateway Connect …"). Lanes with
// no data source come last, each a dashed chip that ends with "Connect":
// they were not checked, so they never read as "no change", and the chip
// opens the way to connect it. Each chip opens its popover.

const MARK = 10;
const dot = { width: MARK, height: MARK, borderRadius: "50%", flexShrink: 0 };

// The cause mark's colour: the failure colour for a change for the worse,
// the success colour for the better, none when the metric has no better side.
const causeColor = (worse) =>
  worse === true
    ? "status.danger.solid"
    : worse === false
      ? "status.success.solid"
      : "text.primary";

/** The state's mark inside a chip; the colour goes on the cause only. */
function StateGlyph({ state, worse = null }) {
  const common = { ml: 0.75, mr: -0.25 };
  if (state === STATE.CAUSE) {
    return (
      <Box
        aria-hidden
        data-testid="why-cause-mark"
        sx={{ ...dot, ...common, bgcolor: causeColor(worse) }}
      />
    );
  }
  if (state === STATE.PARTLY) {
    return (
      <Box
        aria-hidden
        sx={{
          ...dot,
          ...common,
          border: "1.5px solid",
          borderColor: "text.primary",
          background: (theme) =>
            `linear-gradient(90deg, ${theme.palette.text.primary} 50%, ` +
            "transparent 50%)",
        }}
      />
    );
  }
  if (state === STATE.NOT_IT || state === STATE.AFTER) {
    return (
      <Iconify
        aria-hidden
        icon={
          state === STATE.NOT_IT
            ? "solar:check-circle-linear"
            : "solar:clock-circle-linear"
        }
        width={MARK}
        sx={{ ...common, color: "text.tertiary" }}
      />
    );
  }
  if (state === STATE.NOT_TESTED || state === STATE.NOT_CONNECTED) {
    const unconnected = state === STATE.NOT_CONNECTED;
    return (
      <Box
        aria-hidden
        data-testid={unconnected ? "why-unconnected-mark" : undefined}
        sx={{
          ...dot,
          ...common,
          border: "1.5px dashed",
          borderColor: unconnected ? "text.disabled" : "text.tertiary",
        }}
      />
    );
  }
  if (state === STATE.NO_CHANGE) {
    return (
      <Box
        aria-hidden
        sx={{
          ...common,
          width: MARK,
          height: 1.5,
          flexShrink: 0,
          bgcolor: "text.tertiary",
        }}
      />
    );
  }
  return null;
}

StateGlyph.propTypes = {
  state: PropTypes.oneOf(STATE_ORDER).isRequired,
  worse: PropTypes.bool,
};

// The one-line legend in the strip's ⓘ: a mark and one word per state.
function Legend({ worse, unreal = false }) {
  return (
    <Box>
      <Typography variant="s1" component="p" sx={{ mb: 0.75 }}>
        Every source, and what we found.
      </Typography>
      <Stack
        direction="row"
        flexWrap="wrap"
        sx={{ columnGap: 1.5, rowGap: 0.5 }}
      >
        {STATE_ORDER.map((state) => (
          <Stack key={state} direction="row" alignItems="center" gap={0.5}>
            <StateGlyph state={state} worse={worse} />
            <Typography variant="s3">
              {state === STATE.NOT_TESTED
                ? `${stateWord(state, true, unreal)}, or not checked`
                : STATE_WORD[state]}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

Legend.propTypes = { worse: PropTypes.bool, unreal: PropTypes.bool };

// A chip's words: its lane, then "Connect" in the link colour when the lane
// has no data source.
function ChipLabel({ lane, unconnected }) {
  if (!unconnected) return LANE_WORD[lane];
  return (
    <>
      {LANE_WORD[lane]}
      <Box
        component="span"
        data-testid="why-connect-word"
        sx={{ ml: 0.5, color: "text.link" }}
      >
        {CONNECT_WORD}
      </Box>
    </>
  );
}

ChipLabel.propTypes = {
  lane: PropTypes.string.isRequired,
  unconnected: PropTypes.bool,
};

export default function CheckedStrip({
  sources,
  worse = null,
  openLane = null,
  onOpen,
  onFocusLead,
  voice = false,
}) {
  const groups = groupSources(sources);
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      sx={{ columnGap: 1.75, rowGap: 0.5, minHeight: 24 }}
    >
      <Stack
        role="list"
        aria-label="Sources checked"
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        sx={{ columnGap: 1.75, rowGap: 0.75, minWidth: 0 }}
      >
        {groups.map((group, index) => (
          <Stack
            key={`${group.state}-${group.label}`}
            data-state={group.state}
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            // A group with no word of its own starts after a rule, so its
            // chips never read as part of the group before it.
            sx={{
              minWidth: 0,
              ...(!group.label &&
                groups[index - 1]?.label && {
                  borderLeft: "1px solid",
                  borderColor: "divider",
                  pl: 1.75,
                }),
            }}
            gap={0.5}
          >
            {group.label && (
              // A word in front of the group, not a control: each chip
              // names its own state.
              <Typography
                variant="s1"
                aria-hidden
                data-testid="why-group-label"
                sx={{ color: "text.tertiary", mr: 0.25 }}
              >
                {group.label}
              </Typography>
            )}
            {group.sources.map((source) => {
              const unconnected = source.state === STATE.NOT_CONNECTED;
              const quiet = unconnected || source.state === STATE.NO_CHANGE;
              return (
                <Box role="listitem" key={source.lane} sx={{ display: "flex" }}>
                  <Chip
                    size="medium"
                    variant={unconnected ? "outlined" : "filled"}
                    data-lane={source.lane}
                    data-state={source.state}
                    aria-label={chipName(
                      source.lane,
                      source.state,
                      voice,
                      Boolean(source.eventId),
                      source.unreal,
                    )}
                    aria-haspopup="dialog"
                    aria-expanded={openLane === source.lane}
                    icon={<StateGlyph state={source.state} worse={worse} />}
                    label={
                      <ChipLabel lane={source.lane} unconnected={unconnected} />
                    }
                    onClick={(event) => onOpen?.(source, event.currentTarget)}
                    // A double click jumps to the change's row under the
                    // waterfall.
                    onDoubleClick={
                      source.eventId && onFocusLead
                        ? () => onFocusLead(source)
                        : undefined
                    }
                    sx={{
                      bgcolor: unconnected ? "transparent" : "background.muted",
                      borderStyle: unconnected ? "dashed" : undefined,
                      // Quieter, not fainter: no opacity, so the text keeps
                      // its contrast.
                      color: quiet ? "text.secondary" : "text.primary",
                    }}
                  />
                </Box>
              );
            })}
          </Stack>
        ))}
      </Stack>
      <Tooltip
        title={<Legend worse={worse} unreal={sources[0]?.unreal} />}
        describeChild
        arrow
      >
        <IconButton
          size="small"
          aria-label="What the marks mean"
          sx={{ color: "text.disabled" }}
        >
          <Iconify icon="solar:info-circle-linear" width={13} />
        </IconButton>
      </Tooltip>
    </Stack>
  );
}

CheckedStrip.propTypes = {
  /** stripSources(result): eight lanes, already in display order. */
  sources: PropTypes.arrayOf(
    PropTypes.shape({
      lane: PropTypes.string.isRequired,
      state: PropTypes.oneOf(STATE_ORDER).isRequired,
      unreal: PropTypes.bool,
    }),
  ).isRequired,
  /**
   * true for a change for the worse (the cause mark is the failure colour),
   * false for the better (the success colour), null when neither.
   */
  worse: PropTypes.bool,
  /** The lane whose popover is open, if any. */
  openLane: PropTypes.string,
  /** (source, anchorElement) when a chip is clicked. */
  onOpen: PropTypes.func,
  /** (source) when a chip with a change is double-clicked. */
  onFocusLead: PropTypes.func,
  /** A voice project: its model lane is named for its speech models too. */
  voice: PropTypes.bool,
};
