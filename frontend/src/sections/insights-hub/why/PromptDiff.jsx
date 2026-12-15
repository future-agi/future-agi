import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

// A prompt change, old → new: removed lines on the danger tint, added lines
// on the success tint, unchanged lines plain. Nothing shows without a diff.

const MARK = { add: "+", del: "−", same: "" };

const lineColors = {
  add: { bgcolor: "status.success.bg", color: "status.success.fg" },
  del: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
  same: { bgcolor: "transparent", color: "text.secondary" },
};

export default function PromptDiff({ lines }) {
  if (!Array.isArray(lines) || !lines.length) return null;
  return (
    <Box
      role="group"
      aria-label="What changed in the prompt"
      data-testid="why-prompt-diff"
      sx={{
        py: 0.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      {lines.map((line, i) => (
        <Stack
          // Lines repeat, and their order is the diff's: the index is the
          // line's identity.
          key={i}
          direction="row"
          data-op={line.op}
          sx={{ px: 1.5, ...lineColors[line.op] }}
        >
          <Typography
            variant="code_sm"
            component="span"
            sx={{ width: 16, flexShrink: 0 }}
          >
            {MARK[line.op]}
          </Typography>
          <Typography
            variant="code_sm"
            component="span"
            sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
          >
            {line.text}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}

PromptDiff.propTypes = {
  /** promptDiffLines(event.diff): `{ op: "add" | "del" | "same", text }`. */
  lines: PropTypes.arrayOf(
    PropTypes.shape({
      op: PropTypes.oneOf(["add", "del", "same"]).isRequired,
      text: PropTypes.string.isRequired,
    }),
  ),
};
