import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { errorExcerptOf } from "./sandboxLogUtils";

const sentenceCase = (text) => {
  const trimmed = String(text || "").trim();
  if (!trimmed) return "";
  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
};

/**
 * The failing step of a sandbox log and a few redacted lines around its
 * first error run, with an optional button to open the whole log. Terminal-only
 * engine failure records render as one quiet inline row without a mono box;
 * real tracebacks collapse behind "Show error" unless `defaultOpen` is set.
 */
export default function LogExcerpt({
  log,
  onViewAll,
  fallbackText = null,
  fallbackHeading = "Sandbox log",
  defaultOpen = false,
}) {
  const excerpt = useMemo(() => errorExcerptOf(log), [log]);
  const [open, setOpen] = useState(defaultOpen);

  if (!log && !fallbackText) return null;

  const errorLine = excerpt
    ? excerpt.lines.find((l) => l.level === "error") || excerpt.lines[0]
    : null;
  const terminalOnly = Boolean(
    excerpt &&
      (errorLine?.id === "ep-failure" || excerpt.step.id === "failure"),
  );

  if (terminalOnly) {
    const message = sentenceCase(errorLine?.text || fallbackText);
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        data-testid="log-excerpt"
      >
        <Tooltip arrow describeChild title={message}>
          <Typography
            noWrap
            data-testid="log-excerpt-terminal"
            sx={{
              typography: "s3",
              color: "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {message}
          </Typography>
        </Tooltip>
        {onViewAll && (
          <Button
            size="small"
            variant="outlined"
            onClick={onViewAll}
            sx={{ flexShrink: 0 }}
          >
            View full log
          </Button>
        )}
      </Stack>
    );
  }

  const heading = !excerpt
    ? fallbackHeading || "Sandbox log"
    : log?.kind === "trial" || excerpt.step.id === "trial"
      ? "Error in this trial"
      : `Failed at ${excerpt.step.label}`;
  const bodyText = excerpt
    ? excerpt.lines.map((l) => l.text).join("\n")
    : fallbackText;
  const showBody = Boolean(bodyText) && (!excerpt || open);

  return (
    <Box data-testid="log-excerpt">
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ mb: showBody ? 0.75 : 0 }}
      >
        <Typography
          sx={{
            typography: "s1",
            fontWeight: 500,
            color: "text.primary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {heading}
        </Typography>
        {excerpt && Boolean(bodyText) && (
          <Button
            size="small"
            onClick={() => setOpen((prev) => !prev)}
            sx={{ flexShrink: 0 }}
          >
            {open ? "Hide error" : "Show error"}
          </Button>
        )}
        {onViewAll && (
          <Button
            size="small"
            variant="outlined"
            onClick={onViewAll}
            sx={{ flexShrink: 0 }}
          >
            View full log
          </Button>
        )}
      </Stack>
      {showBody && (
        <Box
          data-testid="log-excerpt-detail"
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
            bgcolor: "background.subtle",
            px: 1.5,
            py: 1,
            maxHeight: 200,
            overflow: "auto",
          }}
        >
          <Typography
            component="pre"
            sx={{
              typography: "code_md",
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
  defaultOpen: PropTypes.bool,
};
