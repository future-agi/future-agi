import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, Popover, Stack, Typography } from "@mui/material";
import { CONFIDENCE, CONFIDENCE_WORD } from "./whyApi";

// "How we work this out": the method behind every explanation, as short
// numbered steps, and what each "how sure" word means. Opened from the
// page's ⋯ menu.

export const METHOD_TITLE = "How we work this out";

// Only the checks every explanation runs today. Re-scoring a changed eval,
// splitting new requests from worse handling, and replay join the list
// once the page runs them. A comparison around a release searches for no
// start: it splits at the release time, so the later steps count from the
// start, whichever it is.
export const METHOD_STEPS = [
  "When it started: the number's first move, or the release time.",
  "What changed: every change from 3 days before it started.",
  "Timing fits: the change landed before it started.",
  "Same days: sessions with the change against those without.",
  "Where: the group of sessions it moved most unevenly in.",
];

export const CONFIDENCE_MEANING = [
  {
    key: CONFIDENCE.VERY_LIKELY,
    text: "Timing fits and the same days clearly separate.",
  },
  {
    key: CONFIDENCE.LIKELY,
    text: "A weaker gap, unlike groups, or sources not connected.",
  },
  { key: CONFIDENCE.TIMING_ONLY, text: "No same-days comparison yet." },
  { key: CONFIDENCE.CANT_SEPARATE, text: "Changes landed together." },
];

export default function MethodPopover({ anchorEl, onClose }) {
  const titleId = useId();
  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-labelledby": titleId,
          sx: { width: 360, p: 2 },
        },
      }}
    >
      <Stack gap={1.5} data-testid="why-method">
        <Typography id={titleId} variant="m3">
          {METHOD_TITLE}
        </Typography>
        <Box
          component="ol"
          data-testid="why-method-steps"
          sx={{ m: 0, pl: 2.5, display: "grid", gap: 0.5 }}
        >
          {METHOD_STEPS.map((step) => (
            <Typography key={step} component="li" variant="s1">
              {step}
            </Typography>
          ))}
        </Box>
        <Stack gap={0.5} data-testid="why-method-confidence">
          {CONFIDENCE_MEANING.map(({ key, text }) => (
            <Typography key={key} variant="s3" sx={{ color: "text.secondary" }}>
              <Box
                component="span"
                sx={{ fontWeight: 600, color: "text.primary" }}
              >
                {CONFIDENCE_WORD[key]}
              </Box>
              {` · ${text}`}
            </Typography>
          ))}
        </Stack>
      </Stack>
    </Popover>
  );
}

MethodPopover.propTypes = {
  /** The ⋯ button it opens from; null while closed. */
  anchorEl: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
