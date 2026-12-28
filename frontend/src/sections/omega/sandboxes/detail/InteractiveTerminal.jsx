import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { sandboxKeys } from "../api/queries";
import { INCOMPLETE_RUN_MESSAGE } from "../api/sandboxesApi";
import SandboxIcon from "../components/SandboxIcon";
import { TERMINAL_FIELD_ID, TERMINAL_ID } from "../lib/terminalPlace";
import { openSandboxPtySession } from "../lib/channelClient";
import { END_WAIT_MS, GAVE_UP } from "../lib/execOutput";
import { sandboxErrorText } from "../lib/offerCopy";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
  noLiveTerminalText,
} from "../lib/routeCapabilities";
import {
  formatSeconds,
  isFolderGone,
  timeLimits,
  timeoutChoices,
  WORKSPACE_ROOT,
} from "../lib/runOptions";
import { silenceWatch, STOP_WAIT_MS } from "../lib/silenceWatch";
import {
  addLine,
  addOutput,
  endLines,
  folderAfter,
  isAlone,
  newBlock,
  startsWithCd,
} from "../lib/terminalText";

const monoFont =
  '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const GEOMETRY_PRESETS = [
  { label: "80 × 24", cols: 80, rows: 24 },
  { label: "96 × 24", cols: 96, rows: 24 },
  { label: "120 × 32", cols: 120, rows: 32 },
];

const QUICK_COMMANDS = [
  { label: "System & ID", cmd: "uname -a && id" },
  {
    label: "Kernel Isolation",
    cmd: "grep -E '^(Seccomp|CapEff|NoNewPrivs):' /proc/self/status",
  },
  { label: "Workspace Files", cmd: "ls -la /workspace" },
  { label: "Runtime Version", cmd: "node -v 2>/dev/null || python3 --version" },
  {
    label: "Write Demo File",
    cmd: 'echo "Hello from Omega Sandbox $(date -u +%H:%M:%SZ)" > /workspace/omega-demo.txt && cat /workspace/omega-demo.txt',
  },
];

/** How long a live session may say nothing after a line before the page does. */
const NO_ANSWER_MS = 8_000;

/** Rows of the field; with more lines than that it scrolls. */
const MAX_ROWS = 8;

const UNREAD_LINE =
  "The output of this line can't be read now. It may still run: it is in the list of commands below.";

const LINE_COLOR = { stderr: "error.light", system: "grey.400" };

/** One block of output. It is drawn again only when its text changes. */
const TerminalLine = React.memo(function TerminalLine({ kind, text }) {
  return (
    <Box component="pre" sx={{ color: LINE_COLOR[kind] ?? "grey.150" }}>
      {text}
    </Box>
  );
});

TerminalLine.propTypes = {
  kind: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
};

/**
 * The terminal of a sandbox. Where the deployment offers live sessions it can
 * open one (a WebSocket with a real terminal). Otherwise each line runs as one
 * command of its own, with its output as it comes: the page follows the folder,
 * and says what else a new shell for each line means. With `off` it only shows
 * what it printed: the sandbox takes no commands now.
 */
export default function InteractiveTerminal({
  sandbox,
  caps = null,
  keeps = false,
  off = false,
  onUse,
}) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";

  const ptyAllowedByCaps = isSandboxRouteEnabled(caps, "pty");
  const [ptyRefused, setPtyRefused] = useState(false);
  const [transport, setTransport] = useState("sse");
  const [ptyStatus, setPtyStatus] = useState("idle");
  // Why a live session went away by itself. Until the person has read it, no
  // line is sent: it was meant for that shell and its folder.
  const [lost, setLost] = useState("");
  const [geometry, setGeometry] = useState(GEOMETRY_PRESETS[1]);
  const [cwd, setCwd] = useState(WORKSPACE_ROOT);
  const limits = timeLimits(caps);
  // Only a time that was picked is kept; otherwise the deployment's default.
  const [picked, setPicked] = useState(null);
  const limit = limits ? picked ?? limits.default : null;
  const [input, setInput] = useState("");
  const [running, setRunning] = useState(false);
  // The running command goes on without this page.
  const [isKept, setIsKept] = useState(false);
  const [history, setHistory] = useState([]);
  const [historyIndex, setHistoryIndex] = useState(-1);
  const [lines, setLines] = useState(() => [
    newBlock("system", `${sandbox.name} (${sandbox.id})`),
    // Caps may still be loading here, so this names no live session.
    newBlock(
      "system",
      "Each line runs in a new shell, in the folder shown. cd is remembered. Variables and activated environments are not: join those steps with &&, for example: source venv/bin/activate && python app.py",
    ),
  ]);

  const ptyRef = useRef(null);
  // Runs while a line in the live session has no answer of any kind.
  const waitRef = useRef(null);
  const sseStreamRef = useRef(null);
  const activeExecIdRef = useRef(null);
  // Ctrl+C pressed before the sandbox has named the command.
  const stopWantedRef = useRef(false);
  const saidCdRef = useRef(false);
  const outputRef = useRef(null);
  const inputRef = useRef(null);

  const appendOutput = useCallback((kind, text) => {
    setLines((blocks) => addOutput(blocks, kind, text));
  }, []);
  const appendLine = useCallback((kind, text) => {
    if (text) setLines((blocks) => addLine(blocks, kind, text));
  }, []);

  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines]);
  // Output that came while another tab was open is below: show its end.
  useEffect(() => {
    const el = outputRef.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    let shown = el.offsetHeight > 0;
    const observer = new ResizeObserver(() => {
      const now = el.offsetHeight > 0;
      if (now && !shown) el.scrollTop = el.scrollHeight;
      shown = now;
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  useBeforeUnload(running && !isKept);

  useEffect(
    () => () => {
      clearTimeout(waitRef.current);
      ptyRef.current?.close();
      sseStreamRef.current?.close();
    },
    [],
  );

  const heard = useCallback(() => {
    clearTimeout(waitRef.current);
    waitRef.current = null;
  }, []);
  const sendLive = useCallback(
    (text) => {
      waitRef.current ??= setTimeout(
        () =>
          appendLine(
            "system",
            "The sandbox has not answered since your last line, so it may not have arrived. If nothing comes, close the live session and open it again.",
          ),
        NO_ANSWER_MS,
      );
      ptyRef.current.sendInput(text);
    },
    [appendLine],
  );

  const disconnectPty = useCallback(() => {
    heard();
    ptyRef.current?.close();
    ptyRef.current = null;
    setPtyStatus("idle");
    setTransport("sse");
  }, [heard]);

  const connectPty = useCallback(async () => {
    // PTY is opt-in: never ask for a channel token the caps reply does not offer.
    if (!ptyAllowedByCaps) return;
    onUse?.();
    heard();
    if (ptyRef.current) {
      ptyRef.current.close();
      ptyRef.current = null;
    }
    setPtyStatus("connecting");
    appendLine(
      "system",
      `Opening a live session (${geometry.cols}×${geometry.rows})...`,
    );
    try {
      const controller = await openSandboxPtySession({
        api,
        sandboxId: sandbox.id,
        cols: geometry.cols,
        rows: geometry.rows,
        argv: ["/bin/sh", "-i"],
        onData: (chunk, streamKind) => appendOutput(streamKind, chunk),
        onState: (nextState) => {
          setPtyStatus(nextState);
          if (nextState === "closed" || nextState === "exited") {
            heard();
            ptyRef.current = null;
            setTransport("sse");
          }
        },
        onStarted: () => {
          appendLine(
            "system",
            "Live session open: one shell for all lines, until you close it or leave this page.",
          );
        },
        onExit: ({ exitCode }) => {
          appendLine(
            "system",
            `The live session has ended (exit ${exitCode ?? 0}). Each line runs as a command of its own again.`,
          );
        },
        onHeard: heard,
        onLost: (why) => {
          appendLine("stderr", `The live session was lost (${why}).`);
          setLost(why);
        },
        onError: (msg) => {
          appendLine("stderr", msg);
        },
      });
      ptyRef.current = controller;
      setLost("");
      setTransport("pty");
      setPtyStatus("connected");
      inputRef.current?.focus();
    } catch (error) {
      setPtyStatus("fallback");
      setTransport("sse");
      if (isRouteRefusedByGateway(error)) {
        setPtyRefused(true);
        appendLine(
          "system",
          `${gatewayRefusalCopy("A live session")} Each line still runs as a command of its own.`,
        );
      } else {
        appendLine(
          "system",
          `The live terminal could not be opened${error?.message ? ` (${error.message.replace(/\.$/, "")})` : ""}. Each line still runs as a command of its own.`,
        );
      }
    }
  }, [
    api,
    sandbox.id,
    geometry.cols,
    geometry.rows,
    appendLine,
    appendOutput,
    heard,
    onUse,
    ptyAllowedByCaps,
  ]);

  const handleResize = (nextPreset) => {
    setGeometry(nextPreset);
    if (ptyRef.current && transport === "pty") {
      ptyRef.current.sendResize(nextPreset.cols, nextPreset.rows);
      appendLine(
        "system",
        `The session is ${nextPreset.cols}×${nextPreset.rows} now.`,
      );
    }
  };

  /** After Ctrl+C: stops waiting later, unless the end comes first. */
  const giveUpLater = useCallback((why, ms) => {
    const run = sseStreamRef.current;
    if (!run) return;
    clearTimeout(run.timer);
    run.timer = setTimeout(() => run.giveUp(why), ms);
  }, []);
  const cancelRunning = useCallback(async () => {
    const run = sseStreamRef.current;
    try {
      await api.cancelExec(sandbox.id, activeExecIdRef.current);
    } catch (err) {
      // It has ended meanwhile: there is nothing left to stop.
      if (sseStreamRef.current !== run) return;
      if (err?.status === 404) {
        giveUpLater("over", END_WAIT_MS);
        return;
      }
      clearTimeout(run?.timer);
      appendLine("stderr", err?.message || "Cancel failed.");
    }
  }, [api, sandbox.id, appendLine, giveUpLater]);

  const runSseCommand = useCallback(
    (cmdText) => {
      if (running) return;
      const trimmed = cmdText.trim();
      if (!trimmed) return;
      if (trimmed === "clear") {
        setLines([]);
        return;
      }

      appendLine("prompt", `${cwd} $ ${trimmed}`);

      const folder = cwd.slice(WORKSPACE_ROOT.length + 1);
      let exit = null;
      let lost = null;
      let handle = null;
      const run = {
        close: () => handle.close(),
        giveUp: (why) => {
          lost = GAVE_UP[why];
          handle.close();
        },
      };
      let goesOn = false;
      const silence = silenceWatch(() => {
        if (goesOn) {
          handle.again();
          silence.heard();
        } else run.giveUp("silent");
      }, limit);
      setRunning(true);
      setIsKept(false);
      activeExecIdRef.current = null;
      stopWantedRef.current = false;
      silence.asked();
      handle = api.exec(
        sandbox.id,
        {
          command: trimmed,
          ...(folder ? { cwd: folder } : {}),
          ...(limit ? { timeoutSeconds: limit } : {}),
        },
        {
          keep: keeps,
          onAlive: silence.alive,
          onEvent: (event) => {
            if (!event) return;
            silence.heard();
            const payload = event.json ?? event.data ?? {};
            const text = payload.data ?? payload.chunk;
            if (event.event === "started" && payload.execId) {
              activeExecIdRef.current = payload.execId;
              goesOn = Boolean(payload.isKept);
              setIsKept(goesOn);
              if (goesOn) silence.kept();
              if (stopWantedRef.current) cancelRunning();
            } else if (event.event === "stdout" && typeof text === "string") {
              appendOutput("stdout", text);
            } else if (event.event === "stderr" && typeof text === "string") {
              appendOutput("stderr", text);
            } else if (event.event === "error") {
              appendLine("stderr", payload.message ?? "The command failed.");
            } else if (event.event === "exit") {
              exit = payload;
              endLines(payload, { limit, caps }).forEach((line) =>
                appendLine(line.kind, line.text),
              );
            }
          },
        },
      );
      sseStreamRef.current = run;
      handle.done
        .then(async (result) => {
          // A connection that breaks after the end changes nothing.
          if (result?.ok === false && !exit) {
            appendLine(
              "stderr",
              result.isUnread ? UNREAD_LINE : sandboxErrorText(result),
            );
            return;
          }
          if (!exit) {
            // The connection ended first: never let it look like a good end.
            appendLine("stderr", lost ?? INCOMPLETE_RUN_MESSAGE);
            return;
          }
          if (exit.exitCode === 0) {
            const next = folderAfter(cwd, trimmed);
            if (next?.folder) setCwd(next.folder);
            else if (next?.outside)
              appendLine(
                "system",
                `The folder stays ${cwd}: every line starts inside ${WORKSPACE_ROOT}. To work elsewhere, write it in one line, for example: ${trimmed.replace(/\s*;$/, "")} && ls`,
              );
            else if (
              startsWithCd(trimmed) &&
              (isAlone(trimmed) || !saidCdRef.current)
            ) {
              // Among other commands it is mostly meant for them: said once.
              saidCdRef.current ||= !isAlone(trimmed);
              appendLine(
                "system",
                `The folder stays ${cwd}: only a plain "cd folder" that is sent alone is remembered.`,
              );
            }
          } else if (exit.exitCode === 126 && folder) {
            // Nothing can start in a folder that was deleted meanwhile.
            const gone = await isFolderGone(
              (at) => api.listFiles(sandbox.id, at),
              folder,
            ).catch(() => false);
            if (gone) {
              appendLine(
                "system",
                `${cwd} is not there any more. Back in ${WORKSPACE_ROOT}.`,
              );
              setCwd(WORKSPACE_ROOT);
            }
          }
        })
        .catch((err) => {
          appendLine("stderr", err?.message || "Command stream interrupted.");
        })
        .finally(() => {
          silence.end();
          clearTimeout(run.timer);
          if (sseStreamRef.current === run) sseStreamRef.current = null;
          activeExecIdRef.current = null;
          setRunning(false);
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        });
    },
    [
      api,
      sandbox.id,
      caps,
      cwd,
      keeps,
      limit,
      running,
      appendLine,
      appendOutput,
      cancelRunning,
      queryClient,
      scope,
    ],
  );

  const remember = (cmd) =>
    setHistory((prev) =>
      [cmd, ...prev.filter((item) => item !== cmd)].slice(0, 50),
    );
  const sendCommand = useCallback(
    (rawCmd) => {
      if (lost) return;
      // What is typed into a live session belongs to whatever runs there: an
      // empty line may be an answer, and the session shows it itself.
      if (transport === "pty" && ptyRef.current && !off) {
        sendLive(`${rawCmd}\n`);
        if (rawCmd.trim()) remember(rawCmd.trim());
        setHistoryIndex(-1);
        setInput("");
        return;
      }
      const cmd = rawCmd.trim();
      if (!cmd || off || running) return;
      onUse?.();
      remember(cmd);
      setHistoryIndex(-1);
      setInput("");
      runSseCommand(cmd);
    },
    [running, transport, off, lost, onUse, runSseCommand, sendLive],
  );

  const handleInterrupt = () => {
    if (transport === "pty" && ptyRef.current) {
      sendLive("\x03");
      return;
    }
    if (!running || typeof api.cancelExec !== "function") return;
    if (activeExecIdRef.current) {
      appendLine("system", "^C");
      giveUpLater("stop", STOP_WAIT_MS);
      cancelRunning();
    } else if (!stopWantedRef.current) {
      appendLine("system", "^C");
      giveUpLater("stop", STOP_WAIT_MS);
      stopWantedRef.current = true;
    }
  };

  const goOn = () => {
    setLost("");
    inputRef.current?.focus();
  };

  const handleKeyDown = (event) => {
    if (lost) {
      // Still not a new line, and still not the browser's own Enter.
      if (event.key === "Enter") event.preventDefault();
      return;
    }
    const { selectionStart: caret, value } = event.target;
    if (event.key === "Enter") {
      // As in the Single command runner: Shift+Enter adds a line.
      if (event.shiftKey) return;
      event.preventDefault();
      if (!event.repeat) sendCommand(input);
    } else if (event.key === "ArrowUp") {
      if (history.length === 0 || value.slice(0, caret).includes("\n")) return;
      event.preventDefault();
      const next = Math.min(history.length - 1, historyIndex + 1);
      setHistoryIndex(next);
      setInput(history[next] ?? "");
    } else if (event.key === "ArrowDown") {
      if (historyIndex < 0 || value.slice(caret).includes("\n")) return;
      event.preventDefault();
      if (historyIndex <= 0) {
        setHistoryIndex(-1);
        setInput("");
      } else {
        const next = historyIndex - 1;
        setHistoryIndex(next);
        setInput(history[next] ?? "");
      }
    } else if (
      event.key === "c" &&
      event.ctrlKey &&
      // With text marked, the same keys copy it.
      !String(window.getSelection?.() ?? "")
    ) {
      event.preventDefault();
      if (running || transport === "pty") handleInterrupt();
      else setInput("");
    } else if (event.key === "l" && event.ctrlKey) {
      event.preventDefault();
      setLines([]);
    }
  };

  const rows = input.split("\n").length;
  const canConnectPty =
    !off &&
    typeof api.channelToken === "function" &&
    ptyAllowedByCaps &&
    !ptyRefused;

  return (
    <Box
      id={TERMINAL_ID}
      tabIndex={-1}
      data-testid="interactive-terminal"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      {/* Terminal header bar */}
      <Box
        sx={{
          px: 2,
          py: 1.25,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <SandboxIcon name="terminal" size={16} />
          <Typography typography="s1" fontWeight="fontWeightSemiBold" color="text.primary">
            Terminal
          </Typography>
          <Chip
            size="small"
            color={transport === "pty" ? "success" : "primary"}
            variant="outlined"
            data-testid="terminal-transport-badge"
            label={
              transport === "pty"
                ? `Live session · ${geometry.cols}×${geometry.rows}`
                : "One command at a time"
            }
            sx={{ fontFamily: monoFont }}
          />
        </Box>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          {(canConnectPty || transport === "pty") && (
            <TextField
              select
              size="small"
              aria-label="Terminal size"
              value={geometry.label}
              onChange={(event) => {
                const found = GEOMETRY_PRESETS.find(
                  (item) => item.label === event.target.value,
                );
                if (found) handleResize(found);
              }}
              sx={{ minWidth: 100 }}
              inputProps={{
                "data-testid": "terminal-geometry",
                style: { paddingTop: 4, paddingBottom: 4, fontSize: 11 },
              }}
            >
              {GEOMETRY_PRESETS.map((preset) => (
                <MenuItem key={preset.label} value={preset.label}>
                  {preset.label}
                </MenuItem>
              ))}
            </TextField>
          )}
          {caps && !ptyAllowedByCaps && transport !== "pty" && (
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="terminal-pty-unavailable"
            >
              {noLiveTerminalText(caps)}
            </Typography>
          )}
          {canConnectPty &&
            (transport === "pty" ? (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={disconnectPty}
                data-testid="terminal-pty-disconnect"
              >
                Close live session
              </Button>
            ) : (
              <Button
                size="small"
                variant="outlined"
                color="primary"
                disabled={ptyStatus === "connecting"}
                onClick={connectPty}
                data-testid="terminal-pty-connect"
              >
                {ptyStatus === "connecting" ? "Opening..." : "Open live session"}
              </Button>
            ))}
          {limits && transport !== "pty" && (
            <TextField
              select
              size="small"
              label="Stop after"
              value={limit}
              onChange={(event) => setPicked(Number(event.target.value))}
              sx={{ minWidth: 100 }}
              inputProps={{ "data-testid": "terminal-limit" }}
            >
              {timeoutChoices(caps).map((seconds) => (
                <MenuItem key={seconds} value={seconds}>
                  {formatSeconds(seconds)}
                </MenuItem>
              ))}
            </TextField>
          )}
          <Tooltip title="Stop the running command">
            <span>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={handleInterrupt}
                disabled={transport !== "pty" && !running}
                data-testid="terminal-interrupt"
              >
                Ctrl+C
              </Button>
            </span>
          </Tooltip>
          <Tooltip title="Clear output">
            <IconButton
              size="small"
              aria-label="Clear terminal"
              onClick={() => setLines([])}
              data-testid="terminal-clear"
            >
              <SandboxIcon name="trash" size={14} />
            </IconButton>
          </Tooltip>
        </Box>
      </Box>

      {/* One-click quick probe chips */}
      <Box
        sx={{
          px: 2,
          py: 1,
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Typography typography="s3" color="text.secondary" sx={{ mr: 0.5 }}>
          Quick probes:
        </Typography>
        {QUICK_COMMANDS.map((probe) => (
          <Chip
            key={probe.label}
            size="small"
            variant="outlined"
            label={probe.label}
            disabled={
              off || Boolean(lost) || (running && transport !== "pty")
            }
            onClick={() => sendCommand(probe.cmd)}
            data-testid={`terminal-probe-${probe.label.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`}
            sx={{ cursor: "pointer" }}
          />
        ))}
      </Box>

      {/* Monospace output console */}
      <Box
        ref={outputRef}
        data-testid="terminal-output"
        onClick={() => inputRef.current?.focus()}
        sx={{
          px: 2,
          py: 1.5,
          minHeight: 240,
          maxHeight: 380,
          overflowY: "auto",
          bgcolor: "grey.925",
          color: "grey.150",
          fontFamily: monoFont,
          fontSize: 12,
          lineHeight: 1.55,
          cursor: "text",
          "& pre": {
            m: 0,
            fontFamily: "inherit",
            fontSize: "inherit",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          },
          borderBottom: "1px solid",
          borderColor: "grey.800",
        }}
      >
        {lines.map((line) => (
          <TerminalLine key={line.id} kind={line.kind} text={line.text} />
        ))}
      </Box>

      {lost && !off && (
        <Alert
          severity="warning"
          data-testid="terminal-lost"
          action={
            <Button
              size="small"
              color="inherit"
              onClick={goOn}
              data-testid="terminal-lost-go-on"
            >
              Go on with single commands
            </Button>
          }
        >
          The live session was lost ({lost}). What you type now runs as a
          command of its own in {cwd}.
        </Alert>
      )}

      {/* Interactive shell input row */}
      <Box
        component="form"
        onSubmit={(event) => {
          event.preventDefault();
          sendCommand(input);
        }}
        sx={{
          px: 2,
          py: 1,
          display: "flex",
          alignItems: "center",
          gap: 1,
          bgcolor: "grey.940",
          color: "grey.150",
        }}
      >
        <Typography
          component="span"
          sx={{
            fontFamily: monoFont,
            typography: "s1",
            color: "grey.150",
            flexShrink: 0,
            userSelect: "none",
          }}
        >
          {/* A live session keeps its own folder and shows it itself. */}
          {transport === "pty" ? "$" : `${cwd} $`}
        </Typography>
        <Box
          component="textarea"
          ref={inputRef}
          id={TERMINAL_FIELD_ID}
          // One row for each line, so that pasted lines stay lines.
          rows={Math.min(MAX_ROWS, rows)}
          wrap="off"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={handleKeyDown}
          // Not disabled while a command runs: Ctrl+C has to reach it, and the
          // next command can be typed. Enter sends it only after the end.
          disabled={off}
          // Read-only keeps the cursor here: a key that is on its way must not
          // land on a button.
          readOnly={Boolean(lost)}
          placeholder={
            off
              ? "The sandbox takes no commands now"
              : lost
                ? "Nothing is sent now: see the note above"
                : "Type a command and press Enter"
          }
          aria-label="Interactive terminal command"
          data-testid="terminal-input"
          sx={{
            flex: 1,
            minWidth: 0,
            p: 0,
            border: 0,
            outline: "none",
            resize: "none",
            overflow: rows > MAX_ROWS ? "auto" : "hidden",
            bgcolor: "transparent",
            color: "grey.150",
            fontFamily: monoFont,
            fontSize: 12,
            "&::placeholder": {
              color: "grey.500",
            },
          }}
        />
        <Button
          type="submit"
          size="small"
          variant="contained"
          color="primary"
          disabled={
            off ||
            Boolean(lost) ||
            !input.trim() ||
            (running && transport !== "pty")
          }
          data-testid="terminal-send"
          sx={{ flexShrink: 0 }}
        >
          {running && transport !== "pty" ? "Running..." : "Send"}
        </Button>
      </Box>
    </Box>
  );
}

InteractiveTerminal.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
  /** Its lines go on without the page. */
  keeps: PropTypes.bool,
  off: PropTypes.bool,
  onUse: PropTypes.func,
};
