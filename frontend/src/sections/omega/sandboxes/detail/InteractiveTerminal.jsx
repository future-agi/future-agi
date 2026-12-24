import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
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

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { sandboxKeys } from "../api/queries";
import SandboxIcon from "../components/SandboxIcon";
import { TERMINAL_ID } from "../lib/terminalPlace";
import { openSandboxPtySession } from "../lib/channelClient";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
  UNSUPPORTED_CAPABILITY_COPY,
} from "../lib/routeCapabilities";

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

/** Strip ANSI escape sequences so PTY output reads cleanly in the browser terminal. */
function stripAnsi(raw) {
  // eslint-disable-next-line no-control-regex
  return String(raw || "").replace(/\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07/g, "");
}

function makeLine(kind, text) {
  return {
    id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
    kind,
    text,
  };
}

/**
 * Live interactive browser terminal wired to `omega-ee`:
 * - Primary transport: binary WebSocket PTY (`omega.channel.v1`) with `0x06` TIOCSWINSZ resize.
 * - Automatic fallback: live SSE streaming `POST /workspace/sandboxes/:id/exec` shell with
 *   command history, working directory tracking, and streaming stdout/stderr.
 */
export default function InteractiveTerminal({ sandbox, caps = null }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";

  const ptyAllowedByCaps = isSandboxRouteEnabled(caps, "pty");
  const [ptyRefused, setPtyRefused] = useState(false);
  const [transport, setTransport] = useState("sse");
  const [ptyStatus, setPtyStatus] = useState("idle");
  const [geometry, setGeometry] = useState(GEOMETRY_PRESETS[1]);
  const [cwd, setCwd] = useState("/workspace");
  const [input, setInput] = useState("");
  const [running, setRunning] = useState(false);
  const [history, setHistory] = useState([]);
  const [historyIndex, setHistoryIndex] = useState(-1);
  const [lines, setLines] = useState(() => [
    makeLine(
      "system",
      `Connected to ${sandbox.name} (${sandbox.id}) · /workspace`,
    ),
    // Caps may still be loading here (PTY is opt-in), so the greeting
    // names no PTY state; the header shows Connect Live PTY or why it is absent.
    makeLine("system", "Single-command SSE shell ready. Type any shell command below."),
  ]);

  const ptyRef = useRef(null);
  const sseStreamRef = useRef(null);
  const activeExecIdRef = useRef(null);
  const outputRef = useRef(null);
  const inputRef = useRef(null);

  const appendOutput = useCallback((kind, text) => {
    if (!text) return;
    const cleaned = stripAnsi(text).replace(/\r\n/g, "\n").replace(/\r/g, "");
    if (!cleaned) return;
    setLines((prev) => {
      const next = [...prev, makeLine(kind, cleaned)];
      return next.length > 400 ? next.slice(next.length - 400) : next;
    });
  }, []);

  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines]);

  useEffect(
    () => () => {
      ptyRef.current?.close();
      sseStreamRef.current?.close();
    },
    [],
  );

  const disconnectPty = useCallback(() => {
    ptyRef.current?.close();
    ptyRef.current = null;
    setPtyStatus("idle");
    setTransport("sse");
  }, []);

  const connectPty = useCallback(async () => {
    // PTY is opt-in: never ask for a channel token the caps reply does not offer.
    if (!ptyAllowedByCaps) return;
    if (ptyRef.current) {
      ptyRef.current.close();
      ptyRef.current = null;
    }
    setPtyStatus("connecting");
    appendOutput(
      "system",
      `Opening WebSocket PTY (omega.channel.v1 · ${geometry.cols}×${geometry.rows})...`,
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
            ptyRef.current = null;
            setTransport("sse");
          }
        },
        onStarted: ({ execId }) => {
          appendOutput(
            "system",
            `Live PTY ready (${execId || "omega.channel.v1"} · ${geometry.cols}×${geometry.rows}).`,
          );
        },
        onExit: ({ exitCode }) => {
          appendOutput(
            "system",
            `PTY session exited (code ${exitCode ?? 0}). Switched back to SSE streaming shell.`,
          );
        },
        onError: (msg) => {
          appendOutput("stderr", msg);
        },
      });
      ptyRef.current = controller;
      setTransport("pty");
      setPtyStatus("connected");
      inputRef.current?.focus();
    } catch (error) {
      setPtyStatus("fallback");
      setTransport("sse");
      if (isRouteRefusedByGateway(error)) {
        setPtyRefused(true);
        appendOutput(
          "system",
          `${gatewayRefusalCopy("Interactive PTY")} Using single-command SSE shell.`,
        );
      } else {
        appendOutput(
          "system",
          `Live PTY unavailable (${error?.message || "using SSE exec"}). Streaming SSE shell ready.`,
        );
      }
    }
  }, [api, sandbox.id, geometry.cols, geometry.rows, appendOutput, ptyAllowedByCaps]);

  const handleResize = (nextPreset) => {
    setGeometry(nextPreset);
    if (ptyRef.current && transport === "pty") {
      ptyRef.current.sendResize(nextPreset.cols, nextPreset.rows);
      appendOutput(
        "system",
        `Resized PTY to ${nextPreset.cols}×${nextPreset.rows} (TIOCSWINSZ 0x06).`,
      );
    }
  };

  const runSseCommand = useCallback(
    (cmdText) => {
      if (running) return;
      const trimmed = cmdText.trim();
      if (!trimmed) return;
      if (trimmed === "clear") {
        setLines([]);
        return;
      }

      appendOutput("prompt", `${cwd} $ ${trimmed}`);

      const relCwd =
        cwd === "/workspace"
          ? undefined
          : cwd.replace(/^\/workspace\/?/, "") || undefined;

      setRunning(true);
      activeExecIdRef.current = null;
      const handle = api.exec(
        sandbox.id,
        {
          command: trimmed,
          ...(relCwd ? { cwd: relCwd } : {}),
        },
        {
          onEvent: (event) => {
            if (!event) return;
            const payload = event.json ?? event.data ?? {};
            const text = payload.data ?? payload.chunk;
            if (event.event === "started" && payload.execId) {
              activeExecIdRef.current = payload.execId;
            } else if (event.event === "stdout" && typeof text === "string") {
              appendOutput("stdout", text);
            } else if (event.event === "stderr" && typeof text === "string") {
              appendOutput("stderr", text);
            } else if (event.event === "exit") {
              const code = payload.exitCode;
              const ms = payload.durationMs;
              if (typeof code === "number" && code !== 0) {
                appendOutput(
                  "stderr",
                  `[exit ${code}${Number.isFinite(ms) ? ` · ${ms} ms` : ""}]`,
                );
              }
            }
          },
        },
      );
      sseStreamRef.current = handle;
      handle.done
        .then((result) => {
          if (result && result.ok === false && result.message) {
            appendOutput("stderr", result.message);
          }
          // Update local cwd tracker for simple `cd <subdir>` commands.
          const cdMatch = /^cd\s+([^\s;&|]+)$/.exec(trimmed);
          if (cdMatch) {
            const target = cdMatch[1];
            if (target === "/" || target === "/workspace" || target === "~") {
              setCwd("/workspace");
            } else if (target === "..") {
              const parent = cwd.split("/").slice(0, -1).join("/");
              setCwd(parent.startsWith("/workspace") ? parent : "/workspace");
            } else if (!target.startsWith("/")) {
              setCwd(`${cwd.replace(/\/$/, "")}/${target}`);
            } else if (target.startsWith("/workspace")) {
              setCwd(target);
            }
          }
        })
        .catch((err) => {
          appendOutput("stderr", err?.message || "Command stream interrupted.");
        })
        .finally(() => {
          if (sseStreamRef.current === handle) sseStreamRef.current = null;
          activeExecIdRef.current = null;
          setRunning(false);
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        });
    },
    [api, sandbox.id, cwd, running, appendOutput, queryClient, scope],
  );

  const sendCommand = useCallback(
    (rawCmd) => {
      const cmd = rawCmd.trim();
      if (!cmd) return;
      setHistory((prev) => [cmd, ...prev.filter((item) => item !== cmd)].slice(0, 50));
      setHistoryIndex(-1);
      setInput("");

      if (transport === "pty" && ptyRef.current) {
        appendOutput("prompt", `$ ${cmd}`);
        ptyRef.current.sendInput(`${cmd}\n`);
      } else {
        runSseCommand(cmd);
      }
    },
    [transport, appendOutput, runSseCommand],
  );

  const handleInterrupt = async () => {
    if (transport === "pty" && ptyRef.current) {
      ptyRef.current.sendInput("\x03");
      appendOutput("system", "^C sent to PTY");
      return;
    }
    if (activeExecIdRef.current && typeof api.cancelExec === "function") {
      try {
        await api.cancelExec(sandbox.id, activeExecIdRef.current);
        appendOutput("system", "^C cancel requested");
      } catch (err) {
        appendOutput("stderr", err?.message || "Cancel failed.");
      }
    }
  };

  const handleKeyDown = (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      sendCommand(input);
    } else if (event.key === "ArrowUp") {
      if (history.length === 0) return;
      event.preventDefault();
      const next = Math.min(history.length - 1, historyIndex + 1);
      setHistoryIndex(next);
      setInput(history[next] ?? "");
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      if (historyIndex <= 0) {
        setHistoryIndex(-1);
        setInput("");
      } else {
        const next = historyIndex - 1;
        setHistoryIndex(next);
        setInput(history[next] ?? "");
      }
    } else if (event.key === "c" && event.ctrlKey && !input) {
      event.preventDefault();
      handleInterrupt();
    } else if (event.key === "l" && event.ctrlKey) {
      event.preventDefault();
      setLines([]);
    }
  };

  const canConnectPty =
    typeof api.channelToken === "function" && ptyAllowedByCaps && !ptyRefused;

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
            Interactive Browser Terminal
          </Typography>
          <Chip
            size="small"
            color={transport === "pty" ? "success" : "primary"}
            variant="outlined"
            data-testid="terminal-transport-badge"
            label={
              transport === "pty"
                ? `Live PTY · omega.channel.v1 · ${geometry.cols}×${geometry.rows}`
                : "Live Stream Shell · SSE Exec"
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
              {UNSUPPORTED_CAPABILITY_COPY.pty}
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
                Disconnect PTY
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
                {ptyStatus === "connecting" ? "Connecting PTY..." : "Connect Live PTY"}
              </Button>
            ))}
          <Tooltip title="Send Ctrl+C">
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
            disabled={running && transport !== "pty"}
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
          <Box
            component="pre"
            key={line.id}
            sx={{
              color:
                line.kind === "stderr"
                  ? "error.light"
                  : line.kind === "prompt"
                    ? "grey.150"
                    : line.kind === "system"
                      ? "grey.400"
                      : "grey.150",
            }}
          >
            {line.text}
          </Box>
        ))}
      </Box>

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
          {cwd} $
        </Typography>
        <Box
          component="input"
          ref={inputRef}
          type="text"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={handleKeyDown}
          disabled={running && transport !== "pty"}
          placeholder="Type a bash or python command and press Enter..."
          aria-label="Interactive terminal command"
          data-testid="terminal-input"
          sx={{
            flex: 1,
            minWidth: 0,
            border: 0,
            outline: "none",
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
          disabled={!input.trim() || (running && transport !== "pty")}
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
};
