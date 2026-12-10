import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import Section from "../components/Section";

function buildExecCommand(language, code) {
  if (language === "python") {
    return `python3 -c ${JSON.stringify(code)}`;
  }
  if (language === "javascript") {
    return `node -e ${JSON.stringify(code)}`;
  }
  return code;
}

/**
 * Code runner backed by the real sandbox execution API (never fabricates local output or exit codes).
 */
export default function CodeInterpreterPanel({ sandbox }) {
  const api = useSandboxesApi();
  const [language, setLanguage] = useState("python");
  const [snippet, setSnippet] = useState(
    'import platform\nprint("python", platform.python_version())',
  );
  const [cells, setCells] = useState([]);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState("");

  const handleRunCell = async () => {
    const trimmed = snippet.trim();
    if (!trimmed) return;
    setRunning(true);
    setRunError("");
    const started = performance.now();
    try {
      let res;
      if (typeof api?.runCode === "function") {
        try {
          res = await api.runCode(sandbox.id, { language, code: trimmed });
        } catch (err) {
          if (
            (err?.status === 404 || err?.status === 405) &&
            typeof api?.execCommand === "function"
          ) {
            res = await api.execCommand(
              sandbox.id,
              buildExecCommand(language, trimmed),
            );
          } else {
            throw err;
          }
        }
      } else if (typeof api?.execCommand === "function") {
        res = await api.execCommand(
          sandbox.id,
          buildExecCommand(language, trimmed),
        );
      } else {
        throw new Error("Code execution API is not available for this sandbox.");
      }

      const durationMs =
        typeof res?.durationMs === "number"
          ? res.durationMs
          : Math.round(performance.now() - started);
      const exitCode =
        typeof res?.exitCode === "number"
          ? res.exitCode
          : typeof res?.exit_code === "number"
            ? res.exit_code
            : null;
      const stdout = String(res?.stdout ?? res?.output ?? "");
      const stderr = String(res?.stderr ?? "");

      setCells((prev) => [
        {
          id: `cell_${Date.now().toString(36)}_${prev.length + 1}`,
          language,
          exitCode,
          stdout,
          stderr,
          durationMs,
        },
        ...prev,
      ]);
    } catch (err) {
      setRunError(
        err?.message ||
          "Could not execute code in this sandbox. Verify the sandbox is running.",
      );
    } finally {
      setRunning(false);
    }
  };

  if (sandbox?.state === "destroyed") return null;

  return (
    <Section
      title="Code runner"
      caption="Run Python, JavaScript, or Bash directly inside this sandbox via the workspace exec API."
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
            sx: { fontFamily: "monospace", fontSize: 12, px: 1.5, py: 1 },
          }}
          inputProps={{ "aria-label": "Code interpreter cell" }}
        />

        {runError && <Alert severity="error">{runError}</Alert>}

        {cells.length === 0 && !runError && (
          <Typography typography="s3" color="text.secondary">
            Run a cell to execute code inside this sandbox and view stdout,
            stderr, and exit code.
          </Typography>
        )}

        {cells.map((cell) => (
          <Box
            key={cell.id}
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
                {cell.language} · {cell.durationMs} ms
              </Typography>
              {cell.exitCode !== null && (
                <Typography
                  typography="s3"
                  color={cell.exitCode === 0 ? "success.main" : "error.main"}
                >
                  exit {cell.exitCode}
                </Typography>
              )}
            </Box>
            {cell.stdout && (
              <Box
                component="pre"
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
            {cell.stderr && (
              <Box
                component="pre"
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
          </Box>
        ))}
      </Box>
    </Section>
  );
}

CodeInterpreterPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
