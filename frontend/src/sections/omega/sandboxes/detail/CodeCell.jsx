import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import SandboxIcon from "../components/SandboxIcon";
import { boxesOf, cellNotes, cellStatus, isCellLive } from "../lib/codeCells";
import { formatMs } from "../lib/format";
import { formatSeconds } from "../lib/runOptions";
import { asWritten } from "../lib/terminalText";
import CodeResult, { CodeText } from "./CodeResult";

const LANGUAGES = { python: "Python", javascript: "Node.js", bash: "Bash" };

/** "12 s of 1 min", counted while the cell runs. */
function Elapsed({ since, limit }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.floor((now - since) / 1000));
  return `${formatSeconds(seconds)}${limit ? ` of ${formatSeconds(limit)}` : ""}`;
}

const LONG_SOURCE = { maxHeight: 148 };
const WRAPS = { whiteSpace: "pre-wrap", overflowWrap: "anywhere" };
const PRINTED = {
  ...WRAPS,
  "& > span": { display: "block" },
  "& > .stderr": { color: "error.main" },
};

/** Text of one stream. It is drawn again only when it grows. */
const Printed = React.memo(function Printed({ kind, text }) {
  return (
    <span className={kind} data-testid={`code-cell-${kind}`}>
      {asWritten(text)}
    </span>
  );
});

Printed.propTypes = {
  kind: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
};

/**
 * One run: its code, what it printed, drew and returned, and how it ended. It is
 * drawn again only when it changes, not at every key press in the editor.
 */
function CodeCell({ cell, stopping, onStop, onEdit }) {
  const live = isCellLive(cell);
  const status = cellStatus(cell);
  const tone =
    status.good === undefined
      ? "text.secondary"
      : status.good
        ? "success.main"
        : "error.main";
  const lines = cell.code.split("\n").length;
  const boxes = boxesOf(cell.outputs);
  return (
    <Box
      data-testid="code-interpreter-cell"
      aria-busy={live}
      sx={{
        p: 1.25,
        border: "1px solid",
        borderColor: live ? "primary.main" : "divider",
        borderRadius: 1,
        bgcolor: "background.default",
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        minWidth: 0,
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Typography typography="s3" color="text.secondary" sx={{ mr: "auto" }}>
          {LANGUAGES[cell.language] ?? cell.language}
          {cell.executionCount !== null && ` · In [${cell.executionCount}]`}
          {" · "}
          {live ? (
            <Elapsed since={cell.startedAt} limit={cell.limit} />
          ) : (
            formatMs(cell.end.durationMs)
          )}
          {cell.newSession && " · new Python session"}
        </Typography>
        <Typography
          typography="s3"
          color={tone}
          role="status"
          data-testid="code-cell-status"
        >
          {status.label}
        </Typography>
        {live ? (
          <Button
            key="stop"
            size="small"
            variant="outlined"
            color="inherit"
            disabled={stopping}
            onClick={onStop}
            startIcon={<SandboxIcon name="stop" size={14} />}
            data-testid="code-cell-stop"
          >
            {stopping ? "Stopping…" : "Stop"}
          </Button>
        ) : (
          <Button
            key="edit"
            size="small"
            color="inherit"
            onClick={() => onEdit(cell)}
            aria-label="Put this code back in the editor"
            data-testid="code-cell-edit"
          >
            Edit
          </Button>
        )}
      </Box>
      <CodeText
        testId="code-cell-source"
        color="text.secondary"
        sx={lines > 8 ? LONG_SOURCE : undefined}
      >
        {cell.code}
      </CodeText>
      {cell.lostVariables && (
        <Typography
          typography="s2"
          color="warning.main"
          data-testid="code-cell-lost-variables"
        >
          Python was started again since the cells below, so their variables are
          gone. Run the cells that set them once more.
        </Typography>
      )}
      {cell.cut && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="code-cell-cut"
        >
          Earlier output is not shown here. To keep all of it, send it to a file
          in the sandbox.
        </Typography>
      )}
      {boxes.map((box, index) => {
        const [first] = box;
        const follow = live && index === boxes.length - 1;
        if (first.kind === "result")
          return (
            <CodeResult
              key={first.n}
              result={first.result}
              name={`chart-${cell.executionCount ?? "new"}-${first.n + 1}`}
            />
          );
        if (first.kind === "error")
          return (
            <CodeText
              key={first.n}
              testId="code-cell-error"
              color="error.main"
              follow={follow}
              sx={WRAPS}
            >
              {asWritten(first.text)}
            </CodeText>
          );
        return (
          <CodeText
            key={first.box}
            testId="code-cell-printed"
            follow={follow}
            sx={PRINTED}
          >
            {box.map(({ n, kind, text }) => (
              <Printed key={n} kind={kind} text={text} />
            ))}
          </CodeText>
        );
      })}
      {cellNotes(cell).map((note) => (
        <Typography
          key={note}
          typography="s2"
          color="text.secondary"
          data-testid="code-cell-note"
        >
          {note}
        </Typography>
      ))}
      {!live && status.good && cell.outputs.length === 0 && (
        <Typography typography="s3" color="text.secondary">
          (no output)
        </Typography>
      )}
    </Box>
  );
}

CodeCell.propTypes = {
  cell: PropTypes.object.isRequired,
  stopping: PropTypes.bool,
  onStop: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
};

export default React.memo(CodeCell);
