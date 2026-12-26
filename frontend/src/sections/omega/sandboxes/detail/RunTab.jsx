import React, { useCallback, useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";

import { useKeeping, useSandboxList } from "../api/queries";
import { useSandboxesApi } from "../api/SandboxesApiContext";
import SandboxIcon from "../components/SandboxIcon";
import StatePanel from "../components/StatePanel";
import { PYTHON_TEMPLATE } from "../lib/codeCells";
import { isExecLive, mayStillRun } from "../lib/execOutput";
import {
  hasCustomOptions,
  initialRunOptions,
  normalizeCwd,
  optionsSummary,
  runPayload,
  folderLookup,
  isFolderGone,
  UNDER_A_FILE,
  validateRunOptions,
  workdirLabel,
} from "../lib/runOptions";
import { runningLimitOf } from "../lib/runningLimit";
import CodeInterpreterPanel from "./CodeInterpreterPanel";
import CommandLimit from "./CommandLimit";
import DeletedPanel from "./DeletedPanel";
import InteractiveTerminal from "./InteractiveTerminal";
import KeptCommands from "./KeptCommands";
import RunOptions from "./RunOptions";
import RunOutput from "./RunOutput";
import useExecStream from "./useExecStream";

const monoFont =
  '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/** The Options toggle and the one-line summary of what the next command gets. */
function OptionsBar({ open, onToggle, summary, invalid, panelId }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1,
        flexWrap: "wrap",
      }}
    >
      <Typography
        typography="s2"
        color={invalid ? "error.main" : "text.secondary"}
        data-testid="run-options-summary"
        sx={{ minWidth: 0, overflowWrap: "anywhere" }}
      >
        {invalid ? "Fix the highlighted option to run a command." : summary}
      </Typography>
      <Button
        size="small"
        color="inherit"
        onClick={onToggle}
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        endIcon={
          <SandboxIcon
            name="chevronRight"
            size={14}
            sx={{ transform: open ? "rotate(-90deg)" : "rotate(90deg)" }}
          />
        }
        sx={{ typography: "s2", flexShrink: 0 }}
        data-testid="run-options-toggle"
      >
        Options
      </Button>
    </Box>
  );
}

OptionsBar.propTypes = {
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
  summary: PropTypes.string.isRequired,
  invalid: PropTypes.bool,
  panelId: PropTypes.string.isRequired,
};

export default function RunTab({ sandbox }) {
  const caps = useSandboxList().data?.caps;
  const [command, setCommand] = useState("");
  // Only what the user changed is kept; everything else follows EE's stated
  // defaults, so a time limit untouched before the caps load still becomes
  // EE's default once they do (until then nothing is sent for it).
  const [changed, setChanged] = useState({});
  const current = { ...initialRunOptions(caps), ...changed };
  const [showOptions, setShowOptions] = useState(false);
  const [ranWith, setRanWith] = useState(null);
  const panelId = useId();
  // The one that the output panel follows; the others are listed.
  const [shown, setShown] = useState(null);
  const { keeps, commands: kept } = useKeeping(sandbox, caps, shown);
  const exec = useExecStream(sandbox.id, { keeps });
  const live = isExecLive(exec.state);
  const isUnread = mayStillRun(exec.state);
  useEffect(
    () => setShown(isUnread ? null : exec.state.execId),
    [exec.state.execId, isUnread],
  );
  const api = useSandboxesApi();
  const { watch } = exec;
  const show = useCallback(
    (one) => {
      setRanWith({ cwd: one.cwd, timeoutSeconds: one.timeoutSeconds });
      watch(one);
    },
    [watch],
  );
  // What still runs when the page opens is shown at once, with its output.
  const [hasLooked, setHasLooked] = useState(false);
  useEffect(() => {
    if (hasLooked || !kept) return;
    setHasLooked(true);
    const running = kept.find(({ state }) => state === "running");
    if (running && exec.state.status === "idle") show(running);
  }, [hasLooked, kept, exec.state.status, show]);
  // The folder the last Run found missing. It is shown on the folder field but
  // never disables Run: the next Run looks again (the user may have made it).
  const [missing, setMissing] = useState(null);
  const [checking, setChecking] = useState(false);
  const [terminalUsed, setTerminalUsed] = useState(false);
  const noteTerminalUse = useCallback(() => setTerminalUsed(true), []);
  const optionErrors = validateRunOptions(current, caps);
  const cwd = normalizeCwd(current.cwd);
  const invalid = Object.keys(optionErrors).length > 0;
  const shownErrors =
    !optionErrors.cwd && missing !== null && missing.cwd === cwd
      ? {
          ...optionErrors,
          cwd: missing.isUnderFile
            ? `No folder ${workdirLabel(cwd)} in this sandbox: a part of that path is a file.`
            : `No folder ${workdirLabel(cwd)} in this sandbox. Make it first, for example with mkdir -p ${cwd}`,
        }
      : optionErrors;

  if (sandbox.readOnly) {
    return (
      <StatePanel
        compact
        icon="terminal"
        title="Commands run inside the agent run"
        description="This sandbox belongs to an agent run, so it can't take commands from here."
      />
    );
  }
  if (sandbox.state === "destroyed") {
    return <DeletedPanel sandbox={sandbox} what="run" />;
  }
  // EE resumes a hibernated sandbox on its creator's next command when the
  // sandbox says autoResume; an EE that doesn't resume sends no such field. The
  // page header's Resume is the one Resume either way.
  const waking = sandbox.state === "hibernated" && sandbox.autoResume === true;
  if (sandbox.state !== "active" && !waking && !live) {
    const stopped = ["hibernated", "paused"].includes(sandbox.state);
    const asleep = (
      <StatePanel
        compact
        icon="pause"
        title={
          stopped
            ? `This sandbox is ${sandbox.state}`
            : "This sandbox isn't running"
        }
        description={
          stopped
            ? "Commands run in its container, which starts again when you resume it. Its files are kept."
            : "Commands run in its container, which is not running."
        }
      />
    );
    const ran = exec.state.status !== "idle";
    if (!terminalUsed && !ran) return asleep;
    // What commands printed here stays to be read.
    return (
      <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5, minWidth: 0 }}>
        {asleep}
        {terminalUsed && (
          <InteractiveTerminal
            key="terminal"
            sandbox={sandbox}
            caps={caps}
            keeps={keeps}
            off
          />
        )}
        {ran && (
          <RunOutput state={exec.state} ranWith={ranWith} caps={caps} />
        )}
      </Box>
    );
  }

  // Data work happens in cells, so they come first where they keep variables.
  const cellsFirst = sandbox.template === PYTHON_TEMPLATE;
  const change = (patch) => setChanged((before) => ({ ...before, ...patch }));
  const submit = async (event) => {
    event?.preventDefault();
    const text = command.trim();
    if (!text || live || checking) return;
    if (invalid) {
      setShowOptions(true);
      return;
    }
    // A folder that does not exist would fail inside the container runtime
    // with its own message ("OCI runtime exec failed ... chdir"): look in its
    // parent first. Only a listing that lacks the folder stops the run; a
    // failed lookup leaves the command to EE. A hibernated sandbox's files
    // can't be listed (a read never wakes it), so there the folder is left to
    // EE, which resumes the sandbox first.
    if (!waking && folderLookup(cwd)) {
      setChecking(true);
      try {
        const gone = await isFolderGone(
          (at) => api.listFiles(sandbox.id, at),
          cwd,
        );
        if (gone) {
          setMissing({ cwd, isUnderFile: gone === UNDER_A_FILE });
          setShowOptions(true);
          return;
        }
        setMissing(null);
      } catch {
        // EE answers the command itself.
      } finally {
        setChecking(false);
      }
    }
    setRanWith({ cwd, timeoutSeconds: current.timeoutSeconds });
    exec.run(text, runPayload(current, caps), {
      waking,
      runningLimit: runningLimitOf(caps),
    });
  };

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5, minWidth: 0 }}>
      {waking && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="run-resume-note"
        >
          This sandbox is hibernated. Running a command resumes it first; its
          files are kept.
        </Typography>
      )}
      {cellsFirst && (
        <CodeInterpreterPanel sandbox={sandbox} caps={caps} terminalBelow />
      )}
      <InteractiveTerminal
        key="terminal"
        sandbox={sandbox}
        caps={caps}
        keeps={keeps}
        onUse={noteTerminalUse}
      />
      <Box
        sx={{
          pt: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          minWidth: 0,
        }}
      >
        <Typography typography="s1" fontWeight="fontWeightMedium" color="text.primary">
          Single command runner (with working directory, timeout &amp; env)
        </Typography>
        <Box
          component="form"
          noValidate
          onSubmit={submit}
          sx={{ display: "flex", flexDirection: "column", gap: 1, minWidth: 0 }}
        >
        <Box
          sx={{
            display: "flex",
            gap: 1,
            alignItems: "flex-start",
            flexDirection: { xs: "column", sm: "row" },
          }}
        >
          <TextField
            fullWidth
            multiline
            maxRows={6}
            size="small"
            placeholder="ls -la"
            value={command}
            onChange={(event) => setCommand(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                // A held key must not run a short command again and again.
                if (!event.repeat) submit();
              }
            }}
            helperText="Enter runs, Shift+Enter adds a line."
            InputProps={{
              sx: { "& textarea": { fontFamily: monoFont, fontSize: 12 } },
            }}
            inputProps={{
              "aria-label": "Command",
              "data-testid": "run-command",
            }}
          />
          {/* Two buttons, not one that changes its type: a click on Cancel as
              the command ends would run it again. */}
          {(live || isUnread) && (
            <LoadingButton
              key="cancel"
              variant="outlined"
              color="inherit"
              loading={exec.cancelling}
              disabled={!exec.state.execId}
              onClick={exec.cancel}
              startIcon={<SandboxIcon name="stop" size={14} />}
              sx={{ flexShrink: 0, minWidth: 104 }}
              data-testid="run-cancel"
            >
              Cancel
            </LoadingButton>
          )}
          {!live && (
            <LoadingButton
              key="run"
              type="submit"
              variant="contained"
              color="primary"
              loading={checking}
              disabled={!command.trim() || invalid}
              startIcon={<SandboxIcon name="play" size={14} />}
              sx={{ flexShrink: 0, minWidth: 104 }}
              data-testid="run-submit"
            >
              Run
            </LoadingButton>
          )}
        </Box>
        <OptionsBar
          open={showOptions}
          onToggle={() => setShowOptions((open) => !open)}
          summary={
            hasCustomOptions(current, caps)
              ? optionsSummary(current, caps)
              : `${optionsSummary(current, caps)} (the defaults)`
          }
          invalid={invalid}
          panelId={panelId}
        />
        <CommandLimit caps={caps} testId="run-command-limit" />
        {showOptions && (
          <RunOptions
            id={panelId}
            caps={caps}
            options={current}
            errors={shownErrors}
            disabled={live}
            onChange={change}
          />
        )}
      </Box>
      {exec.cancelError && <Alert severity="error">{exec.cancelError}</Alert>}
      {exec.state.status === "idle" ? (
        <Typography typography="s2" color="text.secondary">
          Output streams here as the command runs. Activity records each command
          with its exit code and duration.
        </Typography>
      ) : (
        <RunOutput state={exec.state} ranWith={ranWith} caps={caps} />
      )}
      {kept && (
        <KeptCommands
          commands={kept}
          shown={shown}
          canOpen={exec.canWatch}
          onOpen={show}
        />
      )}
      {!cellsFirst && <CodeInterpreterPanel sandbox={sandbox} caps={caps} />}
      </Box>
    </Box>
  );
}

RunTab.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
