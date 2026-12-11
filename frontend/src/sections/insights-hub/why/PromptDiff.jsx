import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// A prompt change, old → new: removed lines on the danger tint, added lines
// on the success tint, unchanged lines plain. A header names the template,
// its label and the versions when the change knows them. Nothing shows
// without a diff.

const MARK = { add: "+", del: "−", same: "" };

const lineColors = {
  add: { bgcolor: "status.success.bg", color: "status.success.fg" },
  del: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
  same: { bgcolor: "transparent", color: "text.secondary" },
};

export default function PromptDiff({ lines, title = "" }) {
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
      {title && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          data-testid="why-prompt-diff-title"
          sx={{
            px: 1.5,
            pb: 0.5,
            mb: 0.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon="solar:notes-linear"
            width={14}
            aria-hidden
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
          <Typography
            variant="s3"
            component="span"
            sx={{ color: "text.secondary", overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
        </Stack>
      )}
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
  /** promptDiffTitle(event), e.g. "support-main · refund flow (v2.3 → v2.4)". */
  title: PropTypes.string,
};
