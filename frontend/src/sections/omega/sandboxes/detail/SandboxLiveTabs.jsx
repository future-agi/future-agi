import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { ClosableDialog } from "src/components/custom-dialog";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { sandboxKeys, useScope } from "../api/queries";
import SandboxIcon from "../components/SandboxIcon";
import { sandboxesPath } from "../lib/links";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const QUICK_COMMANDS = [
  { label: "python3 --version", cmd: "python3 --version" },
  { label: "Compute 6×7", cmd: "python3 -c 'print(6 * 7)'" },
  { label: "List files", cmd: "ls -la" },
  { label: "System info", cmd: "uname -a" },
];

export function SandboxTerminalPane({ sandbox }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const [command, setCommand] = useState("");
  const [running, setRunning] = useState(false);
  const [history, setHistory] = useState([]);
  const [histIdx, setHistIdx] = useState(-1);
  const [entries, setEntries] = useState(() => [
    {
      id: "boot",
      kind: "system",
      text: `Connected to ${sandbox.name} (${sandbox.id}) · ${sandbox.image || "omega/python-3.12:latest"}`,
    },
    {
      id: "hint",
      kind: "system",
      text: "Run any shell or Python command below — commands execute live inside this sandbox.",
    },
  ]);
  const outputRef = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => {
    if (outputRef.current) {
      outputRef.current.scrollTop = outputRef.current.scrollHeight;
    }
  }, [entries]);

  const runCmd = useCallback(
    async (rawCmd) => {
      const cmd = String(rawCmd || "").trim();
      if (!cmd || running) return;
      setCommand("");
      setHistory((prev) => [cmd, ...prev.slice(0, 49)]);
      setHistIdx(-1);
      setRunning(true);
      const idBase = `${Date.now()}-${Math.random().toString(16).slice(2, 7)}`;
      setEntries((prev) => [...prev, { id: `${idBase}-cmd`, kind: "cmd", text: `$ ${cmd}` }]);
      try {
        const res = await api.execCommand(sandbox.id, cmd);
        const next = [];
        if (res?.stdout) {
          next.push({ id: `${idBase}-out`, kind: "stdout", text: res.stdout });
        }
        if (res?.stderr) {
          next.push({ id: `${idBase}-err`, kind: "stderr", text: res.stderr });
        }
        next.push({
          id: `${idBase}-meta`,
          kind: "meta",
          exitCode: res?.exitCode ?? 0,
          durationMs: res?.durationMs ?? 0,
        });
        setEntries((prev) => [...prev, ...next]);
        queryClient.invalidateQueries({ queryKey: ["sandbox-logs", scope, sandbox.id] });
      } catch (err) {
        setEntries((prev) => [
          ...prev,
          {
            id: `${idBase}-fail`,
            kind: "stderr",
            text: err?.message || "Command execution failed.",
          },
        ]);
      } finally {
        setRunning(false);
        setTimeout(() => inputRef.current?.focus(), 20);
      }
    },
    [api, queryClient, running, sandbox.id, scope],
  );

  const onKeyDown = (e) => {
    if (e.key === "ArrowUp" && history.length > 0) {
      e.preventDefault();
      const next = Math.min(history.length - 1, histIdx + 1);
      setHistIdx(next);
      setCommand(history[next]);
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (histIdx <= 0) {
        setHistIdx(-1);
        setCommand("");
      } else {
        const next = histIdx - 1;
        setHistIdx(next);
        setCommand(history[next]);
      }
    }
  };

  const isStopped = sandbox.state !== "active";

  return (
    <Box
      data-testid="sandbox-live-terminal"
      sx={{
        display: "flex",
        flexDirection: "column",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.neutral",
        color: "text.primary",
      }}
    >
      {/* Terminal header bar */}
      <Box
        sx={{
          px: 2,
          py: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          bgcolor: "background.paper",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Box
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: isStopped ? "text.disabled" : "status.success.solid",
            }}
          />
          <Typography
            sx={{ fontFamily: MONO, fontSize: 12.5, fontWeight: 600, color: "text.primary" }}
          >
            {sandbox.name} · /workspace
          </Typography>
          <Chip
            size="small"
            variant="outlined"
            color={isStopped ? "default" : "success"}
            label={isStopped ? "Stopped" : "Live shell"}
          />
        </Box>
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.75, flexWrap: "wrap" }}>
          {QUICK_COMMANDS.map((q) => (
            <Button
              key={q.label}
              size="small"
              color="inherit"
              disabled={running || isStopped}
              onClick={() => runCmd(q.cmd)}
              data-testid={`quick-cmd-${q.label.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`}
              sx={{
                fontFamily: MONO,
                minWidth: 0,
              }}
              variant="outlined"
            >
              {q.label}
            </Button>
          ))}
          <Button
            size="small"
            color="inherit"
            onClick={() => setEntries([])}
            sx={{ minWidth: 0 }}
          >
            Clear
          </Button>
        </Box>
      </Box>

      {/* Output pane */}
      <Box
        ref={outputRef}
        data-testid="sandbox-terminal-output"
        onClick={() => inputRef.current?.focus()}
        sx={{
          p: 2,
          minHeight: 300,
          maxHeight: 440,
          overflowY: "auto",
          fontFamily: MONO,
          fontSize: 13,
          lineHeight: 1.55,
          display: "flex",
          flexDirection: "column",
          gap: 0.75,
        }}
      >
        {entries.map((entry) => {
          if (entry.kind === "meta") {
            const ok = entry.exitCode === 0;
            return (
              <Typography
                key={entry.id}
                sx={{
                  fontFamily: MONO,
                  fontSize: 11,
                  color: ok ? "status.success.fg" : "status.danger.fg",
                  opacity: 0.85,
                }}
              >
                exit {entry.exitCode} · {entry.durationMs}ms
              </Typography>
            );
          }
          return (
            <Box
              key={entry.id}
              component="pre"
              sx={{
                m: 0,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                fontFamily: MONO,
                fontSize: 13,
                color:
                  entry.kind === "system"
                    ? "text.secondary"
                    : entry.kind === "cmd"
                      ? "status.info.fg"
                      : entry.kind === "stderr"
                        ? "status.danger.fg"
                        : "text.primary",
                fontWeight: entry.kind === "cmd" ? 600 : 400,
              }}
            >
              {entry.text}
            </Box>
          );
        })}
      </Box>

      {/* Command composer */}
      <Box
        component="form"
        onSubmit={(e) => {
          e.preventDefault();
          runCmd(command);
        }}
        sx={{
          px: 2,
          py: 1.25,
          display: "flex",
          alignItems: "center",
          gap: 1,
          bgcolor: "background.paper",
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ fontFamily: MONO, fontSize: 13, color: "status.success.fg", fontWeight: 600 }}>
          $
        </Typography>
        <Box
          component="input"
          ref={inputRef}
          value={command}
          disabled={running || isStopped}
          onChange={(e) => setCommand(e.target.value)}
          onKeyDown={onKeyDown}
          placeholder={
            isStopped
              ? "Start the sandbox to execute commands..."
              : "Type a command (e.g. python3 main.py) and press Enter..."
          }
          data-testid="sandbox-terminal-input"
          sx={{
            flex: 1,
            border: "none",
            outline: "none",
            bgcolor: "transparent",
            color: "text.primary",
            fontFamily: MONO,
            fontSize: 13,
            "&::placeholder": { color: "text.tertiary" },
          }}
        />
        <LoadingButton
          type="submit"
          size="small"
          variant="contained"
          loading={running}
          disabled={!command.trim() || isStopped}
          data-testid="sandbox-terminal-run"
        >
          Run
        </LoadingButton>
      </Box>
    </Box>
  );
}

SandboxTerminalPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxFilesPane({ sandbox }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const [selectedPath, setSelectedPath] = useState(null);
  const [creating, setCreating] = useState(false);
  const [newPath, setNewPath] = useState("");
  const [newContent, setNewContent] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveErr, setSaveErr] = useState("");

  const filesQuery = useQuery({
    queryKey: ["sandbox-files-live", scope, sandbox.id],
    queryFn: () => api.listFiles(sandbox.id),
  });

  const files = filesQuery.data?.entries ?? sandbox.files ?? [];
  const activeFile =
    files.find((f) => (f.path || f.name) === selectedPath) || files[0] || null;

  const handleCreate = async (e) => {
    e.preventDefault();
    if (!newPath.trim()) return;
    setSaving(true);
    setSaveErr("");
    try {
      await api.createFile(sandbox.id, newPath.trim(), newContent);
      setSelectedPath(newPath.trim());
      setCreating(false);
      setNewPath("");
      setNewContent("");
      queryClient.invalidateQueries({ queryKey: ["sandbox-files-live", scope, sandbox.id] });
    } catch (err) {
      setSaveErr(err?.message || "Failed to save file.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Box
      data-testid="sandbox-files-pane"
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", md: "260px minmax(0, 1fr)" },
        gap: 2,
      }}
    >
      {/* Left file list */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            px: 1.5,
            py: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography typography="s2" fontWeight={600} sx={{ fontFamily: MONO }}>
            /workspace
          </Typography>
          <Button
            size="small"
            variant="outlined"
            onClick={() => setCreating(true)}
            data-testid="sandbox-new-file-btn"
          >
            + New file
          </Button>
        </Box>
        <Box sx={{ display: "flex", flexDirection: "column" }}>
          {files.length === 0 ? (
            <Typography typography="s2" color="text.secondary" sx={{ p: 2 }}>
              No files yet.
            </Typography>
          ) : (
            files.map((f) => {
              const p = f.path || f.name;
              const isSelected = activeFile && (activeFile.path || activeFile.name) === p;
              return (
                <Box
                  key={p}
                  component="button"
                  type="button"
                  onClick={() => setSelectedPath(p)}
                  data-testid={`sandbox-file-${p}`}
                  sx={(theme) => ({
                    all: "unset",
                    boxSizing: "border-box",
                    cursor: "pointer",
                    px: 1.5,
                    py: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    borderBottom: "1px solid",
                    borderColor: "divider",
                    bgcolor: isSelected
                      ? alpha(theme.palette.primary.main, 0.1)
                      : "transparent",
                    "&:hover": { bgcolor: theme.palette.action.hover },
                  })}
                >
                  <Typography
                    typography="s2"
                    fontWeight={isSelected ? 600 : 400}
                    sx={{ fontFamily: MONO }}
                    noWrap
                  >
                    {p}
                  </Typography>
                  <Typography typography="s3" color="text.secondary">
                    {f.size ?? 0} B
                  </Typography>
                </Box>
              );
            })
          )}
        </Box>
      </Box>

      {/* Right file preview */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
          overflow: "hidden",
          minHeight: 280,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <Box
          sx={{
            px: 2,
            py: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Typography typography="s2" fontWeight={600} sx={{ fontFamily: MONO }}>
            {activeFile ? activeFile.path || activeFile.name : "Select a file"}
          </Typography>
          {activeFile && (
            <Typography typography="s3" color="text.secondary">
              {activeFile.size ?? 0} bytes
            </Typography>
          )}
        </Box>
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 2,
            flex: 1,
            fontFamily: MONO,
            fontSize: 12.5,
            lineHeight: 1.6,
            overflow: "auto",
            bgcolor: "background.neutral",
            color: "text.primary",
          }}
        >
          {activeFile?.content ?? "// Select a file on the left to preview its contents."}
        </Box>
      </Box>

      {/* New File Dialog */}
      <ClosableDialog open={creating} onClose={() => setCreating(false)} maxWidth="sm" fullWidth>
        <Box component="form" onSubmit={handleCreate}>
          <DialogTitle>Create file in /workspace</DialogTitle>
          <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 1.5, pt: 1 }}>
            {saveErr && <Alert severity="error">{saveErr}</Alert>}
            <TextField
              size="small"
              label="File path"
              placeholder="script.py"
              value={newPath}
              onChange={(e) => setNewPath(e.target.value)}
              autoFocus
              fullWidth
            />
            <TextField
              size="small"
              label="Contents"
              multiline
              minRows={6}
              value={newContent}
              onChange={(e) => setNewContent(e.target.value)}
              fullWidth
              InputProps={{ sx: { fontFamily: MONO, fontSize: 12.5 } }}
            />
          </DialogContent>
          <DialogActions sx={{ px: 3, pb: 2 }}>
            <Button color="inherit" onClick={() => setCreating(false)}>
              Cancel
            </Button>
            <LoadingButton type="submit" variant="contained" loading={saving} disabled={!newPath.trim()}>
              Save file
            </LoadingButton>
          </DialogActions>
        </Box>
      </ClosableDialog>
    </Box>
  );
}

SandboxFilesPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxLogsPane({ sandbox }) {
  const api = useSandboxesApi();
  const scope = useScope();
  const logsQuery = useQuery({
    queryKey: ["sandbox-logs", scope, sandbox.id],
    queryFn: () => api.logs(sandbox.id),
    refetchInterval: 8000,
  });

  const logs = logsQuery.data ?? sandbox.logs ?? [];

  return (
    <Box
      data-testid="sandbox-logs-pane"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          px: 2,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <Typography typography="s2" fontWeight={600}>
          Runtime & Execution Logs ({logs.length})
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => logsQuery.refetch()}
          disabled={logsQuery.isFetching}
        >
          Refresh
        </Button>
      </Box>
      <Box
        sx={{
          p: 2,
          minHeight: 240,
          maxHeight: 420,
          overflowY: "auto",
          bgcolor: "background.neutral",
          color: "text.primary",
          fontFamily: MONO,
          fontSize: 12.5,
          display: "flex",
          flexDirection: "column",
          gap: 0.75,
        }}
      >
        {logs.length === 0 ? (
          <Typography sx={{ fontFamily: MONO, fontSize: 12.5, color: "text.secondary" }}>
            No log lines recorded yet. Run a command in the Terminal tab to see live logs here.
          </Typography>
        ) : (
          logs.map((entry, idx) => (
            <Box key={`${entry.ts || idx}-${idx}`} sx={{ display: "flex", gap: 1.5 }}>
              <Typography
                component="span"
                sx={{ fontFamily: MONO, fontSize: 11.5, color: "text.tertiary", flexShrink: 0 }}
              >
                {entry.ts ? new Date(entry.ts).toLocaleTimeString() : "--:--:--"}
              </Typography>
              <Typography
                component="span"
                sx={{
                  fontFamily: MONO,
                  fontSize: 11.5,
                  color: entry.level === "error" ? "status.danger.fg" : "status.success.fg",
                  flexShrink: 0,
                  width: 44,
                }}
              >
                {entry.level || "info"}
              </Typography>
              <Typography
                component="span"
                sx={{ fontFamily: MONO, fontSize: 12.5, color: "text.primary", wordBreak: "break-word" }}
              >
                {entry.message}
              </Typography>
            </Box>
          ))
        )}
      </Box>
    </Box>
  );
}

SandboxLogsPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxQuickActions({ sandbox }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const navigate = useNavigate();
  const [busy, setBusy] = useState("");
  const [confirmDelete, setConfirmDelete] = useState(false);

  const isRunning = sandbox.state === "active";

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: sandboxKeys.one(scope, sandbox.id) }),
      queryClient.invalidateQueries({ queryKey: sandboxKeys.list(scope) }),
    ]);
  };

  const runAction = async (kind, fn) => {
    setBusy(kind);
    try {
      await fn();
      await refresh();
    } finally {
      setBusy("");
    }
  };

  return (
    <>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
        <LoadingButton
          size="small"
          variant="outlined"
          color="inherit"
          loading={busy === "restart"}
          disabled={Boolean(busy)}
          onClick={() => runAction("restart", () => api.restart(sandbox.id))}
          data-testid="sandbox-action-restart"
        >
          Restart
        </LoadingButton>
        {isRunning ? (
          <LoadingButton
            size="small"
            variant="outlined"
            color="warning"
            loading={busy === "stop"}
            disabled={Boolean(busy)}
            onClick={() => runAction("stop", () => api.stop(sandbox.id))}
            data-testid="sandbox-action-stop"
          >
            Stop
          </LoadingButton>
        ) : (
          <LoadingButton
            size="small"
            variant="contained"
            color="success"
            loading={busy === "start"}
            disabled={Boolean(busy)}
            onClick={() => runAction("start", () => api.start(sandbox.id))}
            data-testid="sandbox-action-start"
          >
            Start
          </LoadingButton>
        )}
        <Button
          size="small"
          variant="outlined"
          color="error"
          disabled={Boolean(busy)}
          onClick={() => setConfirmDelete(true)}
          startIcon={<SandboxIcon name="trash" size={14} />}
          data-testid="sandbox-action-delete"
        >
          Delete
        </Button>
      </Box>

      <ClosableDialog open={confirmDelete} onClose={() => setConfirmDelete(false)} maxWidth="xs" fullWidth>
        <DialogTitle>Delete sandbox?</DialogTitle>
        <DialogContent>
          <Typography typography="s2" color="text.secondary">
            Permanently terminate <strong>{sandbox.name}</strong> ({sandbox.id}) and remove its
            ephemeral container state.
          </Typography>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button color="inherit" onClick={() => setConfirmDelete(false)}>
            Cancel
          </Button>
          <LoadingButton
            variant="contained"
            color="error"
            loading={busy === "delete"}
            onClick={async () => {
              setBusy("delete");
              try {
                await api.destroy(sandbox.id);
                await queryClient.invalidateQueries({ queryKey: sandboxKeys.list(scope) });
                setConfirmDelete(false);
                navigate(sandboxesPath());
              } finally {
                setBusy("");
              }
            }}
            data-testid="sandbox-confirm-delete"
          >
            Delete sandbox
          </LoadingButton>
        </DialogActions>
      </ClosableDialog>
    </>
  );
}

SandboxQuickActions.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
