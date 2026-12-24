import React, { useCallback } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "notistack";
import { statusColors } from "src/utils/runStatus";
import { copyToClipboard } from "src/utils/copyToClipboard";

const LINE_ROLE = { added: "success", removed: "danger" };

function DiffPane({ title, lines, testId }) {
  const theme = useTheme();
  const lineBg = (type) =>
    LINE_ROLE[type] ? statusColors(theme, LINE_ROLE[type]).bg : "transparent";
  return (
    <Box
      data-testid={testId}
      sx={{
        flex: 1,
        minWidth: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Typography
        variant="caption"
        sx={{
          px: 1.5,
          py: 0.75,
          bgcolor: "action.hover",
          borderBottom: "1px solid",
          borderColor: "divider",
          fontWeight: 600,
          color: "text.secondary",
          letterSpacing: 0.5,
        }}
      >
        {title.toUpperCase()}
      </Typography>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 0,
          flex: 1,
          overflow: "auto",
          fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
          typography: "s3",
          maxHeight: 260,
        }}
      >
        {(lines || []).map((line, index) => (
          <Box
            // aligned rows: index is stable across left/right
            // eslint-disable-next-line react/no-array-index-key
            key={`${line.lineNumber ?? "g"}-${index}`}
            sx={{
              display: "flex",
              bgcolor: lineBg(line.type),
              px: 1,
            }}
          >
            <Box
              component="span"
              sx={{
                width: 32,
                flexShrink: 0,
                color: "text.disabled",
                textAlign: "right",
                pr: 1,
                userSelect: "none",
              }}
            >
              {line.lineNumber ?? ""}
            </Box>
            <Box component="span" sx={{ whiteSpace: "pre" }}>
              {line.text || " "}
            </Box>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

DiffPane.propTypes = {
  title: PropTypes.string.isRequired,
  lines: PropTypes.arrayOf(
    PropTypes.shape({
      text: PropTypes.string,
      type: PropTypes.string,
      lineNumber: PropTypes.number,
    }),
  ),
  testId: PropTypes.string,
};

function LineStatsRow({ label, lines, testId }) {
  const theme = useTheme();
  const added = statusColors(theme, "success");
  const removed = statusColors(theme, "danger");
  return (
    <Stack direction="row" justifyContent="space-between" data-testid={testId}>
      <Typography variant="caption" noWrap sx={{ maxWidth: 90 }}>
        {label}
      </Typography>
      <Typography variant="caption">
        {lines.added ? (
          <Box component="span" sx={{ color: added.fg }}>
            +{lines.added}
          </Box>
        ) : null}
        {lines.added && lines.removed ? " " : null}
        {lines.removed ? (
          <Box component="span" sx={{ color: removed.fg }}>
            -{lines.removed}
          </Box>
        ) : null}
        {!lines.added && !lines.removed ? (
          <Box component="span" sx={{ color: "text.disabled" }}>
            0
          </Box>
        ) : null}
      </Typography>
    </Stack>
  );
}

const LINES_SHAPE = PropTypes.shape({
  added: PropTypes.number,
  removed: PropTypes.number,
});

LineStatsRow.propTypes = {
  label: PropTypes.string.isRequired,
  lines: LINES_SHAPE.isRequired,
  testId: PropTypes.string,
};

export default function SaveAgentCodeTab({
  fileName,
  currentJson = "",
  aligned = { left: [], right: [] },
  totals = { added: 0, removed: 0 },
  perNode = [],
  connectionLines = { added: 0, removed: 0 },
  hasBaseline = false,
  modifiedTitle = "Modified",
}) {
  const theme = useTheme();
  const added = statusColors(theme, "success");
  const removed = statusColors(theme, "danger");
  const handleCopy = useCallback(async () => {
    const copied = await copyToClipboard(currentJson);
    enqueueSnackbar(
      copied ? "Definition copied" : "Could not copy definition",
      { variant: copied ? "success" : "error" },
    );
  }, [currentJson]);

  const handleDownload = useCallback(() => {
    const blob = new Blob([currentJson], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName || "untitled-agent.json";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }, [currentJson, fileName]);

  return (
    <Stack spacing={1.5} data-testid="save-code-tab">
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography
          variant="body2"
          fontWeight={600}
          data-testid="save-code-filename"
        >
          {fileName}
        </Typography>
        <IconButton
          size="small"
          aria-label="Copy definition"
          onClick={handleCopy}
          data-testid="save-code-copy"
        >
          <Iconify icon="solar:copy-bold" width={16} />
        </IconButton>
        <IconButton
          size="small"
          aria-label="Download definition"
          onClick={handleDownload}
          data-testid="save-code-download"
        >
          <Iconify icon="solar:download-minimalistic-bold" width={16} />
        </IconButton>
      </Stack>

      {!hasBaseline ? (
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="save-code-empty"
        >
          The earlier version has no nodes.
        </Typography>
      ) : null}

      <Stack direction="row" spacing={1} alignItems="stretch">
        <DiffPane
          title="Original definition"
          lines={aligned.left}
          testId="save-code-original"
        />
        <DiffPane
          title={modifiedTitle}
          lines={aligned.right}
          testId="save-code-modified"
        />
        <Stack
          spacing={1}
          sx={{ width: 160, flexShrink: 0 }}
          data-testid="save-code-summary"
        >
          <Box
            sx={{
              p: 1.25,
              borderRadius: 1,
              bgcolor: added.bg,
              color: added.fg,
            }}
          >
            <Typography variant="subtitle2" data-testid="save-code-added-total">
              +{totals.added} lines
            </Typography>
          </Box>
          <Box
            sx={{
              p: 1.25,
              borderRadius: 1,
              bgcolor: removed.bg,
              color: removed.fg,
            }}
          >
            <Typography
              variant="subtitle2"
              data-testid="save-code-removed-total"
            >
              -{totals.removed} lines
            </Typography>
          </Box>
          <Stack spacing={0.75} sx={{ maxHeight: 180, overflowY: "auto" }}>
            {perNode.map((node, index) => (
              <LineStatsRow
                key={`${node.status}-${node.id || node.name}-${index}`}
                label={node.name}
                lines={node}
                testId={`save-code-node-stats-${node.name}`}
              />
            ))}
            {connectionLines.added || connectionLines.removed ? (
              <LineStatsRow
                label="Connections"
                lines={connectionLines}
                testId="save-code-connection-stats"
              />
            ) : null}
          </Stack>
        </Stack>
      </Stack>
    </Stack>
  );
}

SaveAgentCodeTab.propTypes = {
  fileName: PropTypes.string,
  currentJson: PropTypes.string,
  aligned: PropTypes.shape({
    left: PropTypes.array,
    right: PropTypes.array,
  }),
  totals: LINES_SHAPE,
  perNode: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      added: PropTypes.number,
      removed: PropTypes.number,
    }),
  ),
  connectionLines: LINES_SHAPE,
  hasBaseline: PropTypes.bool,
  modifiedTitle: PropTypes.string,
};
