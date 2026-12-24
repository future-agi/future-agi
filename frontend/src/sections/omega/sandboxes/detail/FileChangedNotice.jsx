import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { useDebounce } from "src/hooks/use-debounce";

import { baseName } from "../lib/files";
import {
  changedLines,
  edits,
  mergeTexts,
  toEditorText,
} from "../lib/fileMerge";

const monoFont =
  '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/** Lines of a change shown at most; the file itself can be opened for more. */
const MAX_ROWS = 200;
const MARKS = { added: "+", removed: "-", same: " ", gap: "…" };
const COLORS = {
  added: "success.main",
  removed: "error.main",
  same: "text.secondary",
  gap: "text.disabled",
};

/** Joining long texts takes a moment, so it waits until nobody types. */
const TYPING_PAUSE_MS = 500;

/** Comparing only helps to decide: when it fails, the typed text stays in reach. */
function attempt(compare) {
  try {
    return compare();
  } catch {
    return null;
  }
}

function ChangedLines({ before, after }) {
  const rows = useMemo(
    () => attempt(() => changedLines(before, after)),
    [before, after],
  );
  if (!rows) return null;
  const shown = rows.slice(0, MAX_ROWS);
  return (
    <Box
      component="pre"
      data-testid="file-changed-lines"
      sx={{
        m: 0,
        p: 1,
        maxHeight: 200,
        overflow: "auto",
        fontFamily: monoFont,
        fontSize: 11,
        lineHeight: 1.6,
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      {shown.map((row, index) => (
        <Box
          key={index}
          component="span"
          display="block"
          color={COLORS[row.kind]}
        >
          {`${MARKS[row.kind]} ${row.text}`}
        </Box>
      ))}
      {rows.length > shown.length && (
        <Box component="span" display="block" color="text.disabled">
          {`… ${(rows.length - shown.length).toLocaleString()} more lines`}
        </Box>
      )}
    </Box>
  );
}

ChangedLines.propTypes = {
  before: PropTypes.string.isRequired,
  after: PropTypes.string.isRequired,
};

/**
 * The file changed in the sandbox (an agent, a command or a teammate) while it
 * was being edited here. Shows what changed there and lets the person decide;
 * nothing has been written. `now` is the file as it is in the sandbox, or null
 * when it is gone; `base` is the text the person started from (null when the
 * file wasn't there).
 */
export default function FileChangedNotice({
  path,
  base,
  text,
  now,
  busy,
  onKeepBoth,
  onOverwrite,
  onUseTheirs,
}) {
  const name = baseName(path);
  const theirs =
    now && now.encoding === "utf8" && !now.truncated
      ? toEditorText(now.content)
      : null;
  // These two stay the same while the person types on.
  const others = useMemo(
    () =>
      base === null || theirs === null
        ? null
        : attempt(() => edits(base, theirs)),
    [base, theirs],
  );
  const settled = useDebounce(text, TYPING_PAUSE_MS);
  const merged = useMemo(
    () => attempt(() => mergeTexts(base, settled, others)),
    [base, settled, others],
  );
  const keepBoth = () => {
    const joined =
      settled === text ? merged : attempt(() => mergeTexts(base, text, others));
    // The last letters may stand in a line that changed there as well; the
    // button goes away with the next look.
    if (joined !== null) onKeepBoth(joined);
  };
  let title = `${name} changed in the sandbox while you were editing it`;
  let detail = "Your text is not saved yet, and nothing was overwritten.";
  if (!now) {
    title = `${name} was deleted in the sandbox while you were editing it`;
    detail = "Your text is still here. Saving it creates the file again.";
  } else if (base === null) {
    title = `A file named ${name} was made in the sandbox in the meantime`;
    detail = "Your text is not saved yet, and that file was not touched.";
  } else if (theirs === null) {
    detail =
      "It can no longer be shown as text here. Your text is not saved yet, and nothing was overwritten.";
  }
  return (
    <Alert severity="warning" data-testid="file-changed" sx={{ minWidth: 0 }}>
      <AlertTitle sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}>
        {title}
      </AlertTitle>
      <Box
        sx={{ display: "flex", flexDirection: "column", gap: 1, minWidth: 0 }}
      >
        <Typography typography="s2">{detail}</Typography>
        {theirs !== null && (
          <>
            <Typography typography="s2" fontWeight="fontWeightMedium">
              {base === null ? "What is in that file" : "What changed there"}
            </Typography>
            <ChangedLines before={base ?? ""} after={theirs} />
          </>
        )}
        <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
          {merged !== null && (
            <Button
              size="small"
              variant="contained"
              disabled={busy}
              onClick={keepBoth}
              data-testid="file-changed-both"
            >
              Keep both changes
            </Button>
          )}
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={busy}
            onClick={onOverwrite}
            data-testid="file-changed-overwrite"
          >
            {now ? "Replace it with my text" : "Save my text"}
          </Button>
          <Button
            size="small"
            color="inherit"
            disabled={busy}
            onClick={onUseTheirs}
            data-testid="file-changed-theirs"
          >
            {now ? "Discard my text" : "Discard my text and close"}
          </Button>
        </Box>
      </Box>
    </Alert>
  );
}

FileChangedNotice.propTypes = {
  path: PropTypes.string.isRequired,
  base: PropTypes.string,
  text: PropTypes.string.isRequired,
  now: PropTypes.shape({
    encoding: PropTypes.string,
    content: PropTypes.string,
    truncated: PropTypes.bool,
  }),
  busy: PropTypes.bool,
  onKeepBoth: PropTypes.func.isRequired,
  onOverwrite: PropTypes.func.isRequired,
  onUseTheirs: PropTypes.func.isRequired,
};
