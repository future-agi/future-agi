import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { OmegaError } from "src/sections/omega/shared";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { INCOMPLETE_RUN_MESSAGE } from "../api/sandboxesApi";
import Section from "../components/Section";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";

function shellSingleQuote(value) {
  return `'${String(value).replace(/'/g, "'\\''")}'`;
}

function buildExecCommand(language, code) {
  if (language === "python") {
    return `python3 -c ${shellSingleQuote(code)}`;
  }
  if (language === "javascript") {
    return `node -e ${shellSingleQuote(code)}`;
  }
  // Run Bash cells under bash explicitly. Passing the raw snippet lets the
  // exec route fall back to /bin/sh when the image has no bash, which would
  // silently run a "Bash" cell under a different shell. With `bash -c` a
  // missing bash surfaces as the server's real non-zero exit (127).
  return `bash -c ${shellSingleQuote(code)}`;
}

function eventPayload(event) {
  if (!event || typeof event !== "object") return {};
  if (event.json && typeof event.json === "object") return event.json;
  if (event.data && typeof event.data === "object") return event.data;
  if (typeof event.data === "string") {
    try {
      const parsed = JSON.parse(event.data);
      if (parsed && typeof parsed === "object") return parsed;
    } catch {
      return { data: event.data };
    }
  }
  return {};
}

function runViaExecStream(api, sandboxId, command) {
  return new Promise((resolve, reject) => {
    let stdout = "";
    let stderr = "";
    let exitInfo = null;
    let streamError = null;
    const handle = api.exec(
      sandboxId,
      { command },
      {
        onEvent: (event) => {
          const payload = eventPayload(event);
          if (event?.event === "stdout") {
            const text = payload.data ?? payload.chunk ?? "";
            if (typeof text === "string") stdout += text;
          } else if (event?.event === "stderr") {
            const text = payload.data ?? payload.chunk ?? "";
            if (typeof text === "string") stderr += text;
          } else if (event?.event === "exit") {
            exitInfo = payload;
          } else if (event?.event === "error") {
            streamError =
              typeof payload.message === "string"
                ? payload.message
                : "Command execution failed.";
          }
        },
      },
    );
    Promise.resolve(handle?.done)
      .then((doneResult) => {
        if (doneResult && doneResult.ok === false) {
          reject(new OmegaError(doneResult));
          return;
        }
        if (streamError && !exitInfo) {
          reject(new Error(streamError));
          return;
        }
        // No `exit` frame: the stream was cut before the sandbox reported a
        // status. Never present that as a successful `exit 0`.
        const incomplete = exitInfo === null;
        resolve({
          stdout,
          stderr: stderr || (streamError ?? ""),
          exitCode:
            typeof exitInfo?.exitCode === "number"
              ? exitInfo.exitCode
              : incomplete
                ? null
                : streamError || exitInfo?.timedOut || exitInfo?.cancelled
                  ? 1
                  : 0,
          incomplete,
          ...(incomplete ? { failure: INCOMPLETE_RUN_MESSAGE } : {}),
          durationMs:
            typeof exitInfo?.durationMs === "number"
              ? exitInfo.durationMs
              : undefined,
          timedOut: Boolean(exitInfo?.timedOut),
          cancelled: Boolean(exitInfo?.cancelled),
          truncated: Boolean(exitInfo?.truncated),
        });
      })
      .catch(reject);
  });
}

function formatRichResult(item) {
  if (item == null) return "";
  if (typeof item === "string") return item;
  if (typeof item !== "object") return String(item);
  if (typeof item.text === "string" && item.text.length > 0) return item.text;
  if (item.json !== undefined) {
    try {
      return typeof item.json === "string"
        ? item.json
        : JSON.stringify(item.json, null, 2);
    } catch {
      return String(item.json);
    }
  }
  if (typeof item.markdown === "string" && item.markdown.length > 0)
    return item.markdown;
  if (typeof item.latex === "string" && item.latex.length > 0)
    return item.latex;
  if (typeof item.html === "string" && item.html.length > 0) return item.html;
  return "";
}

function formatErrorObject(err) {
  if (!err) return "";
  if (typeof err === "string") return err;
  if (typeof err === "object") {
    if (Array.isArray(err.traceback) && err.traceback.length > 0) {
      return err.traceback.join("\n");
    }
    const header = [err.name, err.value].filter(Boolean).join(": ");
    return header || err.message || "";
  }
  return String(err);
}

function normalizeCodeResponse(res, fallbackDurationMs) {
  const durationMs =
    typeof res?.durationMs === "number"
      ? res.durationMs
      : typeof res?.duration_ms === "number"
        ? res.duration_ms
        : fallbackDurationMs;
  const stdout = String(res?.stdout ?? res?.output ?? "");
  const stderr = String(res?.stderr ?? "");
  const rawResults = Array.isArray(res?.results)
    ? res.results
    : res?.result !== undefined
      ? [res.result]
      : [];
  const results = rawResults.map(formatRichResult).filter(Boolean);
  const errorText = formatErrorObject(res?.error);
  const failure = typeof res?.failure === "string" ? res.failure : "";
  const timedOut = Boolean(res?.timedOut);
  const cancelled = Boolean(res?.cancelled);
  const interrupted = Boolean(res?.interrupted);
  const truncated = Boolean(res?.truncated);
  const incomplete = Boolean(res?.incomplete);
  const executionCount =
    typeof res?.executionCount === "number" ? res.executionCount : null;

  let exitCode =
    typeof res?.exitCode === "number"
      ? res.exitCode
      : typeof res?.exit_code === "number"
        ? res.exit_code
        : null;
  if (exitCode === null && !incomplete) {
    exitCode =
      errorText || failure || timedOut || cancelled || interrupted ? 1 : 0;
  }

  return {
    stdout,
    stderr,
    results,
    errorText,
    failure,
    exitCode,
    durationMs,
    executionCount,
    timedOut,
    cancelled,
    interrupted,
    truncated,
    incomplete,
  };
}

function shouldFallbackToExec(err) {
  if (!err) return false;
  if (isRouteRefusedByGateway(err)) return true;
  return (
    err.code === "code_interpreter_unavailable" ||
    err.status === 404 ||
    err.status === 405 ||
    err.status === 409 ||
    err.status === 400
  );
}

/**
 * Code runner backed by the real sandbox SSE code-interpreter & exec APIs
 * (never fabricates local output or exit codes).
 */
export default function CodeInterpreterPanel({ sandbox, caps = null }) {
  const api = useSandboxesApi();
  const codeRunnerAllowed = isSandboxRouteEnabled(caps, "codeRunner");
  const [language, setLanguage] = useState("python");
  const [snippet, setSnippet] = useState(
    'import platform\nprint("python", platform.python_version())',
  );
  const [cells, setCells] = useState([]);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState("");
  const [routeRefused, setRouteRefused] = useState(false);

  const handleRunCell = async () => {
    const trimmed = snippet.trim();
    if (!trimmed || !codeRunnerAllowed || routeRefused) return;
    setRunning(true);
    setRunError("");
    const started = performance.now();
    try {
      let res;
      const canStreamExec = typeof api?.exec === "function";
      const canRunCode = typeof api?.runCode === "function";

      if (language === "python" && canRunCode) {
        try {
          res = await api.runCode(sandbox.id, {
            language: "python",
            code: trimmed,
          });
        } catch (err) {
          if (shouldFallbackToExec(err) && canStreamExec) {
            res = await runViaExecStream(
              api,
              sandbox.id,
              buildExecCommand(language, trimmed),
            );
          } else {
            throw err;
          }
        }
      } else if (canStreamExec) {
        res = await runViaExecStream(
          api,
          sandbox.id,
          buildExecCommand(language, trimmed),
        );
      } else if (canRunCode) {
        res = await api.runCode(sandbox.id, { language, code: trimmed });
      } else {
        throw new Error(
          "Code execution API is not available for this sandbox.",
        );
      }

      const parsed = normalizeCodeResponse(
        res,
        Math.round(performance.now() - started),
      );

      setCells((prev) => [
        {
          id: `cell_${Date.now().toString(36)}_${prev.length + 1}`,
          language,
          ...parsed,
        },
        ...prev,
      ]);
    } catch (err) {
      if (isRouteRefusedByGateway(err)) {
        setRouteRefused(true);
        setRunError(gatewayRefusalCopy("Code runner"));
      } else {
        setRunError(
          err?.message ||
            "Could not execute code in this sandbox. Verify the sandbox is running.",
        );
      }
    } finally {
      setRunning(false);
    }
  };

  if (sandbox?.state === "destroyed") return null;

  if (!codeRunnerAllowed || routeRefused) {
    return (
      <Section
        title="Code runner"
        caption="Run Python, JavaScript, or Bash directly inside this sandbox via the workspace code-interpreter and exec streams."
        testId="sandbox-code-interpreter"
      >
        <Alert severity="info" data-testid="code-interpreter-unavailable">
          {runError || gatewayRefusalCopy("Code runner")}
        </Alert>
      </Section>
    );
  }

  return (
    <Section
      title="Code runner"
      caption="Run Python, JavaScript, or Bash directly inside this sandbox via the workspace code-interpreter and exec streams."
      testId="sandbox-code-interpreter"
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
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
            sx={{ minWidth: 140 }}
            inputProps={{ "data-testid": "code-interpreter-language" }}
          >
            <MenuItem value="python">Python 3</MenuItem>
            <MenuItem value="javascript">Node.js</MenuItem>
            <MenuItem value="bash">Bash</MenuItem>
          </TextField>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={running || !snippet.trim()}
            onClick={handleRunCell}
            data-testid="code-interpreter-run"
          >
            {running ? "Running..." : "Run cell"}
          </Button>
        </Box>

        <TextField
          size="small"
          multiline
          minRows={3}
          value={snippet}
          onChange={(e) => setSnippet(e.target.value)}
          InputProps={{
            sx: { fontFamily: "monospace", fontSize: 12 },
          }}
          sx={{ "& .MuiInputBase-input": { px: 1.5, py: 1 } }}
          inputProps={{ "aria-label": "Code interpreter cell" }}
        />

        {runError && (
          <Alert severity="error" data-testid="code-interpreter-error">
            {runError}
          </Alert>
        )}

        {cells.length === 0 && !runError && (
          <Typography typography="s3" color="text.secondary">
            Run a cell to execute code inside this sandbox and view stdout,
            stderr, results, and exit status.
          </Typography>
        )}

        {cells.map((cell) => {
          const hasBody = Boolean(
            cell.stdout ||
              cell.stderr ||
              cell.results.length > 0 ||
              cell.errorText ||
              cell.failure,
          );
          const statusLabel = cell.incomplete
            ? "no exit status"
            : cell.timedOut
              ? "timed out"
              : cell.cancelled
                ? "cancelled"
                : cell.failure
                  ? "kernel stopped"
                  : `exit ${cell.exitCode}`;
          const succeeded =
            !cell.incomplete &&
            !cell.timedOut &&
            !cell.cancelled &&
            !cell.failure &&
            !cell.errorText &&
            cell.exitCode === 0;
          return (
            <Box
              key={cell.id}
              data-testid="code-interpreter-cell"
              sx={{
                p: 1.25,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                bgcolor: "background.default",
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                }}
              >
                <Typography typography="s3" color="text.secondary">
                  {cell.language}
                  {cell.executionCount !== null
                    ? ` · In [${cell.executionCount}]`
                    : ""}{" "}
                  · {cell.durationMs} ms
                </Typography>
                <Typography
                  typography="s3"
                  color={succeeded ? "success.main" : "error.main"}
                  data-testid="code-cell-status"
                >
                  {statusLabel}
                </Typography>
              </Box>
              {cell.stdout && (
                <Box
                  component="pre"
                  data-testid="code-cell-stdout"
                  sx={{
                    m: 0,
                    fontFamily: "monospace",
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                  }}
                >
                  {cell.stdout}
                </Box>
              )}
              {cell.results.map((resultText, idx) => (
                <Box
                  key={idx}
                  component="pre"
                  data-testid="code-cell-result"
                  sx={{
                    m: 0,
                    fontFamily: "monospace",
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    color: "text.primary",
                  }}
                >
                  {resultText}
                </Box>
              ))}
              {cell.stderr && (
                <Box
                  component="pre"
                  data-testid="code-cell-stderr"
                  sx={{
                    m: 0,
                    fontFamily: "monospace",
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    color: "error.main",
                  }}
                >
                  {cell.stderr}
                </Box>
              )}
              {cell.errorText && (
                <Box
                  component="pre"
                  data-testid="code-cell-error"
                  sx={{
                    m: 0,
                    fontFamily: "monospace",
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    color: "error.main",
                  }}
                >
                  {cell.errorText}
                </Box>
              )}
              {cell.failure && (
                <Typography typography="s3" color="error.main">
                  {cell.failure}
                </Typography>
              )}
              {!hasBody && succeeded && (
                <Typography typography="s3" color="text.secondary">
                  (no output)
                </Typography>
              )}
              {cell.truncated && (
                <Typography typography="s3" color="text.secondary">
                  Output was truncated at the sandbox output limit.
                </Typography>
              )}
            </Box>
          );
        })}
      </Box>
    </Section>
  );
}

CodeInterpreterPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
};
