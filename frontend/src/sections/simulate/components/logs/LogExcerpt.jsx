import PropTypes from "prop-types";
import { useMemo } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { errorExcerptOf } from "./sandboxLogUtils";

const MONO = "ui-monospace, Menlo, monospace";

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

  const heading = !excerpt
    ? fallbackHeading || "Sandbox log"
    : log?.kind === "trial" || excerpt.step.id === "trial"
      ? "Error in this trial"
      : `Failed at ${excerpt.step.label}`;
  const bodyText = excerpt
    ? excerpt.lines.map((l) => l.text).join("\n")
    : fallbackText;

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
      {Boolean(bodyText) && (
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
      )}
    </Box>
  );
}

LogExcerpt.propTypes = {
  log: PropTypes.object,
  onViewAll: PropTypes.func,
  fallbackText: PropTypes.string,
  fallbackHeading: PropTypes.string,
};
