import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";

import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";

import SandboxIcon from "../components/SandboxIcon";
import Section from "../components/Section";
import { CODE_FONT, CODE_START, isCellLive } from "../lib/codeCells";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";
import { formatSeconds, timeLimits, timeoutChoices } from "../lib/runOptions";
import { goToTerminal } from "../lib/terminalPlace";
import CodeCell from "./CodeCell";
import useCodeCells from "./useCodeCells";

const CAPTION =
  "Run Python, JavaScript or Bash in this sandbox, cell by cell. In a Python data sandbox, charts and tables show here.";

const RESTART_HELPS = new Set(["busy", "broken", "restart"]);

/** The newest cells are open. The others wait behind a button. */
const CELLS_OPEN = 3;

/** Why the last press of Run ran nothing, with the way on. */
function RunProblem({ problem, code, onAgain, onRestart }) {
  const canRestart = RESTART_HELPS.has(problem.kind) && Boolean(onRestart);
  return (
    <Alert
      severity={problem.kind === "busy" ? "warning" : "error"}
      data-testid="code-interpreter-error"
      sx={{ "& .MuiAlert-message": { flexGrow: 1 } }}
    >
      {problem.message}
      {problem.kind !== "refused" && (
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, pt: 1 }}>
          {problem.kind !== "restart" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onAgain({ resume: problem.kind === "asleep" })}
              data-testid="code-interpreter-again"
            >
              {problem.kind === "asleep" ? "Resume and run" : "Try again"}
            </Button>
          )}
          {canRestart && (
            <LoadingButton
              size="small"
              color="inherit"
              loading={code.restarting}
              onClick={onRestart}
              data-testid="code-interpreter-restart-busy"
            >
              Restart Python
            </LoadingButton>
          )}
        </Box>
      )}
    </Alert>
  );
}

RunProblem.propTypes = {
  problem: PropTypes.shape({
    kind: PropTypes.string,
    message: PropTypes.string,
  }).isRequired,
  code: PropTypes.object.isRequired,
  onAgain: PropTypes.func.isRequired,
  onRestart: PropTypes.func,
};

/**
 * Cells of code run in the sandbox. Python keeps its variables between cells
 * where the sandbox has a Python session (the Python data template); there and
 * elsewhere the output, the errors and the exit status are the sandbox's own.
 * `terminalBelow`: the cells stand above the terminal, so they lead to it.
 */
export default function CodeInterpreterPanel({
  sandbox,
  caps = null,
  terminalBelow = false,
}) {
  const limits = useMemo(() => timeLimits(caps), [caps]);
  const code = useCodeCells(sandbox, { limits });
  // The field is drawn from here: the kept text follows a moment later, and a
  // field that waits for its own text moves the cursor to the end.
  const [text, setText] = useState(code.code);
  const { change, stop } = code;
  const write = useCallback(
    (next) => {
      setText(next);
      change({ code: next });
    },
    [change],
  );
  const [restarting, setRestarting] = useState(false);
  const [unfolded, setUnfolded] = useState(false);
  const earlier = code.cells.length - CELLS_OPEN;
  const live = code.running !== null;
  const field = useRef(null);
  const pressedStop = useRef(false);
  const stopCell = useCallback(() => {
    pressedStop.current = true;
    stop();
  }, [stop]);
  // Text that was not run yet and that "Edit" has replaced: it can come back.
  const [replaced, setReplaced] = useState(null);
  const latest = useRef(null);
  latest.current = { text, language: code.language, cells: code.cells };
  const editCell = useCallback(
    ({ language, code: source }) => {
      const { cells, ...draft } = latest.current;
      const typed = draft.text.trim();
      if (
        typed &&
        typed !== CODE_START.code &&
        typed !== source &&
        !cells.some((cell) => cell.code === typed)
      )
        setReplaced(draft);
      change({ language });
      write(source);
    },
    [change, write],
  );
  const bringBack = () => {
    setReplaced(null);
    change({ language: replaced.language });
    write(replaced.text);
    field.current?.focus();
  };
  // The Stop button goes away with the run, and the keyboard's place with it.
  useEffect(() => {
    if (live || !pressedStop.current) return;
    pressedStop.current = false;
    if (document.activeElement === document.body)
      field.current?.focus({ preventScroll: true });
  }, [live]);
  const refused = isRouteRefusedByGateway(code.problem?.error);

  if (sandbox?.state === "destroyed") return null;

  if (!isSandboxRouteEnabled(caps, "codeRunner") || refused) {
    return (
      <Section
        title="Code runner"
        caption={CAPTION}
        testId="sandbox-code-interpreter"
      >
        <Alert severity="info" data-testid="code-interpreter-unavailable">
          {gatewayRefusalCopy("Code runner")}
        </Alert>
      </Section>
    );
  }

  const asleep = sandbox.state === "hibernated";
  const canRun = !live && text.trim() !== "";
  const runText = ({ resume }) => code.run({ resume, text });
  const run = () =>
    canRun && runText({ resume: asleep && code.language === "python" });

  return (
    <Section
      title="Code runner"
      caption={CAPTION}
      testId="sandbox-code-interpreter"
      action={
        terminalBelow &&
        code.cells.length > 0 && (
          <Button
            size="small"
            color="inherit"
            onClick={goToTerminal}
            data-testid="code-interpreter-terminal"
          >
            Go to browser terminal
          </Button>
        )
      }
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "flex-end",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          <TextField
            select
            size="small"
            label="Runtime"
            value={code.language}
            onChange={(event) => code.change({ language: event.target.value })}
            sx={{ minWidth: 140 }}
            inputProps={{ "data-testid": "code-interpreter-language" }}
          >
            <MenuItem value="python">Python 3</MenuItem>
            <MenuItem value="javascript">Node.js</MenuItem>
            <MenuItem value="bash">Bash</MenuItem>
          </TextField>
          {limits && (
            <TextField
              select
              size="small"
              label="Stop after"
              value={code.limit ?? limits.default}
              onChange={(event) =>
                code.change({ limit: Number(event.target.value) })
              }
              sx={{ minWidth: 120 }}
              inputProps={{ "data-testid": "code-interpreter-limit" }}
            >
              {timeoutChoices(caps).map((seconds) => (
                <MenuItem key={seconds} value={seconds}>
                  {formatSeconds(seconds)}
                </MenuItem>
              ))}
            </TextField>
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun}
            onClick={run}
            startIcon={<SandboxIcon name="play" size={14} />}
            data-testid="code-interpreter-run"
          >
            {live ? "Running..." : "Run cell"}
          </Button>
          <Box sx={{ ml: "auto", display: "flex", gap: 1 }}>
            {code.restart && code.cells.some((cell) => cell.kernel) && (
              <LoadingButton
                size="small"
                color="inherit"
                loading={code.restarting}
                onClick={() => setRestarting(true)}
                data-testid="code-interpreter-restart"
              >
                Restart Python
              </LoadingButton>
            )}
            {code.cells.some((cell) => !isCellLive(cell)) && (
              <Button
                size="small"
                color="inherit"
                onClick={code.clear}
                data-testid="code-interpreter-clear"
              >
                Clear cells
              </Button>
            )}
          </Box>
        </Box>

        <TextField
          size="small"
          multiline
          minRows={3}
          maxRows={20}
          value={text}
          onChange={(event) => write(event.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              (event.shiftKey || event.ctrlKey || event.metaKey)
            ) {
              event.preventDefault();
              // A key that is held down runs the cell once.
              if (!event.repeat) run();
            }
          }}
          helperText="Shift+Enter runs the cell. It goes on while you use other tabs; closing this window stops it."
          InputProps={{ sx: CODE_FONT }}
          sx={{ "& .MuiInputBase-input": { px: 1.5, py: 1 } }}
          inputRef={field}
          inputProps={{ "aria-label": "Code interpreter cell" }}
        />

        {replaced && (
          <Box
            sx={{ display: "flex", flexWrap: "wrap", alignItems: "center" }}
            data-testid="code-interpreter-replaced"
          >
            <Typography typography="s2" color="text.secondary">
              The code you had typed was replaced.
            </Typography>
            <Button size="small" color="inherit" onClick={bringBack}>
              Bring it back
            </Button>
          </Box>
        )}
        {asleep && code.language === "python" && !code.problem && !live && (
          <Typography typography="s2" color="text.secondary">
            This sandbox is hibernated. Running a cell resumes it first; its
            files are kept, variables from earlier cells are gone.
          </Typography>
        )}
        {code.fresh && code.language === "python" && (
          <Alert severity="info" data-testid="code-interpreter-fresh">
            {code.fresh}
          </Alert>
        )}
        {code.problem && (
          <RunProblem
            problem={code.problem}
            code={code}
            onAgain={runText}
            onRestart={code.restart ? () => setRestarting(true) : null}
          />
        )}
        {code.restarting && (
          <Typography typography="s2" color="text.secondary" role="status">
            Restarting Python…
          </Typography>
        )}
        {code.restarted && !code.restarting && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="code-interpreter-restarted"
          >
            Python was started again. Its variables are cleared; files are kept.
          </Typography>
        )}
        {code.stopError && (
          <Alert severity="error">
            The cell could not be stopped. {code.stopError}
          </Alert>
        )}

        {code.cells.length === 0 && !code.problem && (
          <Typography typography="s3" color="text.secondary">
            Output, results and errors of each cell show here as they come.
          </Typography>
        )}

        {(unfolded ? code.cells : code.cells.slice(0, CELLS_OPEN)).map(
          (cell) => (
            <CodeCell
              key={cell.id}
              cell={cell}
              stopping={code.stopping}
              onStop={stopCell}
              onEdit={editCell}
            />
          ),
        )}
        {earlier > 0 && (
          <Button
            size="small"
            color="inherit"
            aria-expanded={unfolded}
            onClick={() => setUnfolded((open) => !open)}
            sx={{ alignSelf: "flex-start" }}
            data-testid="code-interpreter-earlier"
          >
            {unfolded
              ? "Hide earlier cells"
              : `Show ${earlier} earlier ${earlier === 1 ? "cell" : "cells"}`}
          </Button>
        )}
      </Box>
      <ConfirmDialog
        open={restarting}
        title="Restart Python in this sandbox?"
        body="A cell that is still running stops and all variables are cleared, also for your other windows. Files are kept."
        cancelLabel="Keep it running"
        confirmLabel="Restart Python"
        onClose={() => setRestarting(false)}
        onConfirm={() => {
          setRestarting(false);
          code.restart();
        }}
      />
    </Section>
  );
}

CodeInterpreterPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
  terminalBelow: PropTypes.bool,
};
