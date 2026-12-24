import React, { Fragment, useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Chip, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  PATH_TOGGLE,
  lastStepIndex,
  shareText,
  shortText,
  sideName,
  stepLabel,
  stepTip,
} from "./whyBehaviour";

// Each side's most common path through its runs, as two rows of step pills
// joined by arrows: the side on the left, the share of that side's runs that
// follow this exact path on the right. A step only the other side takes is
// shown as a ghost pill (dashed, no fill, tertiary), so the rows line up.
// When the change made things worse, the last step of the runs with it is
// the one pill in the failure colour. A pill's tooltip holds its full name
// and its median time. A step or side name cut short, or a pill with a time,
// takes focus, so the keyboard reaches the tooltip. When the rows and the
// path would pass the section's word cap, the path starts folded behind one
// button, which stays in place to fold it again.

// A ghost keeps the outlined chip with a dashed border that shows in dark
// too; a step that is taken keeps the theme's neutral chip as it is.
const GHOST = {
  bgcolor: "transparent",
  borderStyle: "dashed",
  borderColor: "border.strong",
  color: "text.tertiary",
};

function Step({ step, failing = false }) {
  const label = shortText(step.name);
  const tip = stepTip(step, failing);
  // The tooltip says more than the pill: a name cut short, or a time.
  const focusable = label !== step.name || Boolean(!step.ghost && step.ms);
  return (
    <Box
      role="listitem"
      aria-label={stepLabel(step, failing)}
      data-ghost={step.ghost ? "true" : "false"}
      data-failing={failing ? "true" : "false"}
      sx={{ display: "flex" }}
    >
      <Tooltip title={tip} describeChild>
        <Chip
          size="small"
          variant={step.ghost ? "outlined" : "filled"}
          // The design system draws a status chip as a tint with darker text.
          color={failing ? "error" : "default"}
          label={label}
          tabIndex={focusable ? 0 : undefined}
          sx={step.ghost ? GHOST : undefined}
        />
      </Tooltip>
    </Box>
  );
}

Step.propTypes = {
  step: PropTypes.shape({
    name: PropTypes.string.isRequired,
    ghost: PropTypes.bool,
    ms: PropTypes.number,
  }).isRequired,
  failing: PropTypes.bool,
};

function PathRow({ side, label, failing = false }) {
  const share = shareText(side.share);
  // A long prompt name reads by its version ("Prompt v2.4"); the tooltip
  // keeps the full name.
  const name = sideName(label);
  const last = failing ? lastStepIndex(side) : -1;
  const shareTip = side.truncated
    ? `${share} of ${label} runs begin with these steps`
    : `${share} of ${label} runs follow this exact path`;
  return (
    <Box
      data-testid="why-path-row"
      sx={{
        display: "grid",
        gridTemplateColumns: "96px minmax(0, 1fr) auto",
        columnGap: 1.5,
        alignItems: "center",
      }}
    >
      <Tooltip title={label}>
        <Typography
          variant="s3"
          noWrap
          tabIndex={name !== label ? 0 : undefined}
          sx={{ color: "text.tertiary" }}
        >
          {name}
        </Typography>
      </Tooltip>
      <Stack
        role="list"
        aria-label={`${label}, most common path`}
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={0.5}
      >
        {side.steps.map((step, index) => (
          <Fragment key={`${step.name}-${index}`}>
            {index > 0 && (
              <Iconify
                aria-hidden
                icon="solar:arrow-right-linear"
                width={11}
                sx={{ color: "text.disabled" }}
              />
            )}
            <Step step={step} failing={index === last} />
          </Fragment>
        ))}
        {side.truncated && (
          <Box role="listitem" aria-label="More steps follow">
            <Typography
              variant="s3"
              aria-hidden
              sx={{ color: "text.tertiary" }}
            >
              …
            </Typography>
          </Box>
        )}
      </Stack>
      {share ? (
        <Tooltip title={shareTip}>
          <Typography
            variant="s1"
            tabIndex={0}
            sx={{
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {share}
          </Typography>
        </Tooltip>
      ) : (
        <Box />
      )}
    </Box>
  );
}

PathRow.propTypes = {
  side: PropTypes.shape({
    steps: PropTypes.array.isRequired,
    share: PropTypes.number,
    truncated: PropTypes.bool,
  }).isRequired,
  label: PropTypes.string.isRequired,
  failing: PropTypes.bool,
};

export default function PathDiff({
  path,
  sides,
  folded = false,
  failing = false,
}) {
  const [open, setOpen] = useState(!folded);
  const pathId = useId();
  const rows = open && (
    <Stack id={pathId} gap={1} data-testid="why-path-diff">
      <PathRow side={path.a} label={sides.a} />
      <PathRow side={path.b} label={sides.b} failing={failing} />
    </Stack>
  );
  if (!folded) return rows;
  return (
    <Stack gap={1} alignItems="flex-start">
      <Button
        size="small"
        color="inherit"
        aria-expanded={open}
        aria-controls={open ? pathId : undefined}
        startIcon={
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={13}
            sx={{ transform: open ? "rotate(180deg)" : "none" }}
          />
        }
        onClick={() => setOpen((value) => !value)}
        sx={{ px: 0.5, color: "text.secondary" }}
      >
        {PATH_TOGGLE}
      </Button>
      {rows}
    </Stack>
  );
}

PathDiff.propTypes = {
  /** pathOf(summary.path): both sides' steps, ghosts included. */
  path: PropTypes.shape({
    a: PropTypes.object.isRequired,
    b: PropTypes.object.isRequired,
  }).isRequired,
  /** The two sides' names: `a` without the change, `b` with it. */
  sides: PropTypes.shape({ a: PropTypes.string, b: PropTypes.string })
    .isRequired,
  /** Start folded behind one button, to keep the section's word cap. */
  folded: PropTypes.bool,
  /**
   * The runs with the change went worse: the last step of their path is
   * drawn in the failure colour.
   */
  failing: PropTypes.bool,
};
