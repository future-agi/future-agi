import React, { useId } from "react";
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
import { LANE_ICON, LANE_WORD } from "./whyApi";

// The split of cost per run for changes that landed together: tokens per
// run and price per token, each a bar on a shared track, sized by how much
// it moved cost per run (the two multiply into it), and its change. Both
// bars carry one colour, from the way cost per run moved, which can differ
// from the way total spend moved; the sign is in the number. The values
// before and after sit in each row's tooltip.

// Where each row's track starts (px): after a name alone, or after a name
// and its lane's chip. Room for the longest name, "Tokens per session",
// whole at the body size, and beside a "Prompt" chip.
const NAME_ONLY = 124;
const NAME_WITH_CHIP = 208;

// The bars' colour: the failure colour when cost per run rose, the success
// colour when it fell, none when it held.
const barColor = (total) =>
  total > 0
    ? "status.danger.solid"
    : total < 0
      ? "status.success.solid"
      : "text.primary";

export default function FactorBars({ model }) {
  const titleId = useId();
  if (!model?.rows?.length) return null;
  const color = barColor(model.total);
  // A lane's chip beside a name needs room for both ("Price per token"
  // and "Model"), so every row's name gets it when any row has a chip.
  const nameRoom = model.rows.some((row) => row.lane)
    ? NAME_WITH_CHIP
    : NAME_ONLY;
  // The design's title, "Cost split"; the ⓘ says what the parts multiply
  // into, counted per session for a topic and per run for the project.
  const per = model.per ?? "run";
  const tip =
    "How much each part moved. They multiply into the change in cost per " +
    `${per}, ${model.totalText}.`;
  return (
    <Box
      component="section"
      aria-labelledby={titleId}
      data-testid="why-factors"
      sx={{ flex: "1 1 320px", minWidth: 0, maxWidth: 480 }}
    >
      <Stack direction="row" alignItems="center" gap={0.25}>
        <Typography id={titleId} variant="m3" component="h4">
          Cost split
        </Typography>
        <Tooltip title={tip} describeChild arrow>
          <IconButton
            size="small"
            aria-label="How to read the cost split"
            sx={{ p: 0.25, color: "text.secondary" }}
          >
            <Iconify icon="solar:info-circle-linear" width={11} />
          </IconButton>
        </Tooltip>
      </Stack>
      <Stack role="list" gap={0.5} sx={{ mt: 1 }}>
        {model.rows.map((row) => (
          <Tooltip key={row.key} title={row.tip} describeChild arrow>
            <Stack
              role="listitem"
              tabIndex={0}
              // A list item takes no name from its text, so it is named
              // here; the tooltip describes it.
              aria-label={[row.label, LANE_WORD[row.lane], row.changeText]
                .filter(Boolean)
                .join(", ")}
              direction="row"
              alignItems="center"
              gap={1.5}
              data-testid="why-factor"
              data-factor={row.key}
              data-lane={row.lane ?? undefined}
              sx={{
                minHeight: 28,
                borderRadius: "4px",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: 2,
                },
              }}
            >
              {/* The name (and a chip, when one names the change) gives up
                  its room first on a narrow panel, so the change always
                  shows; every row starts its track at the same place. */}
              <Box
                data-testid="why-factor-name"
                sx={{
                  flexGrow: 0,
                  flexShrink: 1,
                  flexBasis: nameRoom,
                  minWidth: 0,
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                }}
              >
                <Typography variant="s1" noWrap sx={{ minWidth: 0 }}>
                  {row.label}
                </Typography>
                {row.lane && (
                  <Chip
                    size="small"
                    data-testid="why-factor-lane"
                    icon={<Iconify icon={LANE_ICON[row.lane]} width={13} />}
                    label={LANE_WORD[row.lane]}
                    sx={{ bgcolor: "background.muted" }}
                  />
                )}
              </Box>
              <Box
                aria-hidden
                data-testid="why-factor-track"
                sx={{
                  flex: 1,
                  minWidth: 32,
                  height: 8,
                  borderRadius: "4px",
                  bgcolor: "background.muted",
                  overflow: "hidden",
                }}
              >
                <Box
                  data-testid="why-factor-bar"
                  sx={{
                    width: `${row.width}%`,
                    height: "100%",
                    borderRadius: "4px",
                    bgcolor: color,
                  }}
                />
              </Box>
              <Typography
                variant="s1"
                data-testid="why-factor-change"
                sx={{
                  minWidth: 48,
                  flexShrink: 0,
                  textAlign: "right",
                  fontWeight: 500,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {row.changeText}
              </Typography>
            </Stack>
          </Tooltip>
        ))}
      </Stack>
    </Box>
  );
}

FactorBars.propTypes = {
  /** costFactorsModel(explanation), or null to show nothing. */
  model: PropTypes.shape({
    rows: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        label: PropTypes.string.isRequired,
        lane: PropTypes.string,
        changeText: PropTypes.string.isRequired,
        width: PropTypes.number.isRequired,
        tip: PropTypes.string.isRequired,
      }),
    ).isRequired,
    /** The change in cost per run, `after / before − 1`; sets the colour. */
    total: PropTypes.number.isRequired,
    totalText: PropTypes.string.isRequired,
    /** What the cost is counted per: "session" or "run". */
    per: PropTypes.string,
  }),
};
