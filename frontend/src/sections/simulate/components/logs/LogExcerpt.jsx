import PropTypes from "prop-types";
import { useMemo } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { errorExcerptOf } from "./sandboxLogUtils";

const MONO = "ui-monospace, Menlo, monospace";

const GENERIC_FAILURE_STEP_RE = /^(?:failure|failed|error)$/i;

function excerptHeading(excerpt, log, fallbackHeading) {
  if (!excerpt) return fallbackHeading || "Sandbox log";
  if (log?.kind === "trial" || excerpt.step?.id === "trial") {
    return "Error in this trial";
  }
  const label = String(excerpt.step?.label || "").trim();
  if (
    !label ||
    excerpt.step?.id === "failure" ||
    GENERIC_FAILURE_STEP_RE.test(label)
  ) {
    return "Failure details";
  }
  return `Failed at ${label}`;
}

function isPlainEngineSentence(excerpt, text) {
  if (!excerpt || !text) return false;
  if (excerpt.step?.id !== "failure") return false;
  if (text.includes("\n")) return false;
  // Stack traces, shell commands, or exception class prefixes stay monospace.
  if (
    /^\$\s|Traceback\b|Error:|Exception:|File\s+"|:\d+:|\tat\s+/.test(
      text.trim(),
    )
  ) {
    return false;
  }
  return true;
}

function toSentenceCase(text) {
  const trimmed = String(text || "").trim();
  if (!trimmed) return "";
  const capitalized = trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
  return /[.!?]$/.test(capitalized) ? capitalized : `${capitalized}.`;
}

/**
 * The failing step of a sandbox log and a few redacted lines around its
 * first error, with an optional button to open the whole log. Falls back to
 * `fallbackText` inside the same bordered mono box when no error excerpt is
 * available (e.g. a stopped build with plain failure text).
 */
export default function LogExcerpt({
  log,
  onViewAll,
  fallbackText = null,
  fallbackHeading = "Sandbox log",
}) {
  const excerpt = useMemo(() => errorExcerptOf(log), [log]);
  if (!log && !fallbackText) return null;

  const heading = excerptHeading(excerpt, log, fallbackHeading);
  const rawBodyText = excerpt
    ? excerpt.lines.map((l) => l.text).join("\n")
    : fallbackText;
  const plainProse = isPlainEngineSentence(excerpt, rawBodyText);
  const bodyText = plainProse ? toSentenceCase(rawBodyText) : rawBodyText;

  return (
    <Box data-testid="log-excerpt">
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.75 }}>
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {heading}
        </Typography>
        {onViewAll && (
          <Button
            size="small"
            variant="outlined"
            onClick={onViewAll}
            sx={{
              color: "text.primary",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            View full log
          </Button>
        )}
      </Stack>
      {Boolean(bodyText) &&
        (plainProse ? (
          <Typography
            data-testid="log-excerpt-summary"
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            {bodyText}
          </Typography>
        ) : (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "6px",
              bgcolor: "background.neutral",
              px: 1.5,
              py: 1,
              maxHeight: 200,
              overflow: "auto",
            }}
          >
            <Typography
              component="pre"
              sx={{
                fontFamily: MONO,
                fontSize: 12,
                fontWeight: 400,
                lineHeight: "18px",
                color: "text.primary",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                m: 0,
              }}
            >
              {bodyText}
            </Typography>
          </Box>
        ))}
    </Box>
  );
}

LogExcerpt.propTypes = {
  log: PropTypes.object,
  onViewAll: PropTypes.func,
  fallbackText: PropTypes.string,
  fallbackHeading: PropTypes.string,
};
