import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { changedFiles } from "../lib/diff";

import { isPicture } from "./FileViewer";
import ToneChip from "./ToneChip";

const PRE_SX = {
  m: 0,
  p: 1.5,
  maxHeight: 520,
  overflow: "auto",
  borderRadius: 1,
  border: "1px solid",
  borderColor: "divider",
  bgcolor: "background.neutral",
  fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
  fontSize: 12.5,
};

function lineColor(line) {
  if (line.startsWith("+") && !line.startsWith("+++")) return "success.dark";
  if (line.startsWith("-") && !line.startsWith("---")) return "error.dark";
  if (line.startsWith("@@")) return "info.main";
  return "text.primary";
}

// Why a file's change has no lines to read here.
function noLinesText(path) {
  return isPicture(path)
    ? "A picture. Open it to see it."
    : "The checks recorded no lines for this change: it is too long, or it is not text. Read the whole file instead.";
}

// One changed file: its name, then its lines, or why there are none and a
// button that opens the file itself.
function FileChange({ path, lines, onOpenFile }) {
  const readable = lines && !isPicture(path);
  return (
    <Box
      data-testid="hub-diff-file"
      data-path={path || undefined}
      sx={{ minWidth: 0, display: "flex", flexDirection: "column", gap: 0.75 }}
    >
      {path && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1.5,
          }}
        >
          <Typography
            component="h3"
            typography="code_md"
            color="text.primary"
            sx={{ fontWeight: 600, overflowWrap: "anywhere", minWidth: 0 }}
          >
            {path}
          </Typography>
          {onOpenFile && (
            <Button
              size="small"
              color="inherit"
              onClick={() => onOpenFile(path)}
              aria-label={`Open ${path}`}
              sx={{ flexShrink: 0, color: "text.secondary" }}
            >
              Open file
            </Button>
          )}
        </Box>
      )}
      {readable ? (
        <Box component="pre" sx={PRE_SX}>
          {lines.map((line, index) => (
            <Box
              key={index}
              component="span"
              sx={{
                display: "block",
                whiteSpace: "pre",
                color: lineColor(line),
              }}
            >
              {line || " "}
            </Box>
          ))}
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          {noLinesText(path)}
        </Typography>
      )}
    </Box>
  );
}

FileChange.propTypes = {
  path: PropTypes.string,
  lines: PropTypes.arrayOf(PropTypes.string),
  onOpenFile: PropTypes.func,
};

// The diff against the previous approved version (SPEC §4.2 row 9, §5.2):
// highlights first (new keys, new live models, a changed disclosure), then the
// file lists, the manifest field changes and each file's changed lines.
export default function DiffView({ diff, previous, onOpenFile }) {
  if (!diff) {
    return (
      <Typography
        typography="s2"
        color="text.secondary"
        data-testid="hub-diff-none"
      >
        {previous
          ? "No changes were recorded against the previous version."
          : "A new entry: there is no previous version to compare with."}
      </Typography>
    );
  }
  const files = diff.files || {};
  return (
    <Box
      data-testid="hub-diff"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Typography typography="s2" color="text.secondary">
        {`Compared with the approved version ${diff.previous || previous}.`}
      </Typography>
      {(diff.highlights || []).length > 0 && (
        <Box sx={{ display: "flex", gap: 0.75, flexWrap: "wrap" }}>
          {diff.highlights.map((text) => (
            <ToneChip key={text} tone="attention" label={text} />
          ))}
        </Box>
      )}
      <Box sx={{ display: "grid", gap: 0.5 }}>
        {["added", "removed", "changed"].map((kind) =>
          (files[kind] || []).length ? (
            <Typography
              key={kind}
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              <Box
                component="span"
                sx={{
                  fontWeight: 600,
                  color: "text.primary",
                  textTransform: "capitalize",
                }}
              >
                {`${kind}: `}
              </Box>
              {files[kind].join(", ")}
            </Typography>
          ) : null,
        )}
      </Box>
      {(diff.manifest || []).length > 0 && (
        <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
          {diff.manifest.map((change) => (
            <li key={change.field}>
              <Typography typography="s2" sx={{ overflowWrap: "anywhere" }}>
                <Box component="code" sx={{ fontWeight: 600 }}>
                  {change.field}
                </Box>
                {`: ${JSON.stringify(change.before)} → ${JSON.stringify(change.after)}`}
              </Typography>
            </li>
          ))}
        </Box>
      )}
      {changedFiles(diff).map((file) => (
        <FileChange key={file.path} {...file} onOpenFile={onOpenFile} />
      ))}
    </Box>
  );
}

DiffView.propTypes = {
  diff: PropTypes.object,
  previous: PropTypes.string,
  onOpenFile: PropTypes.func,
};
