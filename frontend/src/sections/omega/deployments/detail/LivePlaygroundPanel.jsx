import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useInRouterContext } from "react-router-dom";

import Section from "src/components/section";
import { RouterLink } from "src/routes/components";
import ConnectedModelSelect from "src/sections/gateway/providers/ConnectedModelSelect";
import ConnectedAccountTestResult from "src/sections/gateway/providers/ConnectedAccountTestResult";
import useConnectedAccountModels, {
  CONNECTED_ACCOUNTS_MANAGE_PATH,
  useConnectedTestRun,
} from "src/sections/gateway/providers/hooks/useConnectedAccountModels";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";

/**
 * Split-pane Live Streaming Playground wired to the real deployment invoke API
 * (and optional Connected Accounts direct model test). Shows a clear disabled
 * state when the deployment is not live/healthy and never fabricates outputs,
 * traceAI spans, or eval scores.
 */
export default function LivePlaygroundPanel({ deployment }) {
  const api = useDeploymentsApi();
  const [lane, setLane] = useState("stable");
  const [prompt, setPrompt] = useState("");
  const [copiedKey, setCopiedKey] = useState("");
  const [connectedKey, setConnectedKey] = useState("");
  const { connectedModels, groupedByProvider } = useConnectedAccountModels();
  const connectedRun = useConnectedTestRun();
  const inRouter = useInRouterContext();
  const connectedModel =
    connectedModels.find((m) => m.id === connectedKey) || null;

  const [running, setRunning] = useState(false);
  const [invokeError, setInvokeError] = useState("");
  const [run, setRun] = useState(null);

  const depStatus = String(deployment?.status || "").toLowerCase();
  const isHealthy =
    Boolean(deployment?.id) &&
    !deployment?.stopped &&
    (depStatus === "live" ||
      depStatus === "running" ||
      depStatus === "healthy");
  const hasCanary = Boolean(
    deployment?.canary && deployment.canary.status === "active",
  );

  const baseOrigin = deployment?.url || "";
  const endpoints = baseOrigin
    ? [
        { key: "mcp", label: "MCP Streamable HTTP", url: `${baseOrigin}/mcp` },
        {
          key: "a2a",
          label: "A2A Agent Card",
          url: `${baseOrigin}/.well-known/agent.json`,
        },
        {
          key: "sse",
          label: "SSE Runs Stream",
          url: `${baseOrigin}/studio/v1/runs/stream`,
        },
      ]
    : [];

  const handleInvoke = async (event) => {
    event.preventDefault();
    const text = prompt.trim();
    if (!text) return;
    if (connectedModel) {
      if (connectedRun.running) return;
      connectedRun.run({
        provider: connectedModel.provider,
        modelId: connectedModel.modelId,
        prompt: text,
      });
      return;
    }
    if (!isHealthy || running) return;
    setRunning(true);
    setInvokeError("");
    const started = performance.now();
    try {
      const invokeFn = api.invokeEndpoint || api.playgroundInvoke;
      const data = await invokeFn(deployment.id, {
        input: text,
        prompt: text,
        lane,
      });
      const elapsed = Math.round(performance.now() - started);
      setRun({
        runId: data?.runId || data?.run_id || `run_${Date.now().toString(36)}`,
        revision:
          data?.revision ??
          deployment?.liveRevision ??
          deployment?.revision ??
          "—",
        lane,
        output:
          data?.output ??
          data?.response ??
          data?.result?.output ??
          JSON.stringify(data, null, 2),
        latencyMs: data?.latencyMs ?? data?.latency_ms ?? elapsed,
        tokensIn: data?.tokensIn ?? data?.usage?.prompt_tokens ?? null,
        tokensOut: data?.tokensOut ?? data?.usage?.completion_tokens ?? null,
        evals: data?.evals || null,
        spans: Array.isArray(data?.spans) ? data.spans : [],
      });
    } catch (err) {
      setInvokeError(err?.message || "Deployment invocation failed.");
    } finally {
      setRunning(false);
    }
  };

  const handleCopy = (key, text) => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(text).catch(() => {});
    }
    setCopiedKey(key);
    setTimeout(() => setCopiedKey(""), 1600);
  };

  return (
    <Box
      data-testid="deployment-live-playground"
      sx={{ display: "flex", flexDirection: "column", gap: 2, mt: 2 }}
    >
      {/* Split-pane Live Streaming Playground */}
      <Section
        variant="panel"
        title="Live streaming playground & traceAI readout"
      >
        {!isHealthy && !connectedModel && (
          <Alert
            severity="info"
            variant="outlined"
            sx={{ mb: 1.5 }}
            data-testid="playground-unavailable-alert"
          >
            Start or deploy a healthy revision to test in Playground
          </Alert>
        )}
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "1.25fr 1fr" },
            gap: 2,
          }}
        >
          {/* Left: Prompt + Output */}
          <Box
            component="form"
            onSubmit={handleInvoke}
            sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}
          >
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
                label="Target lane"
                value={lane}
                onChange={(e) => setLane(e.target.value)}
                disabled={!isHealthy || Boolean(connectedModel)}
                sx={{ minWidth: 150 }}
                inputProps={{ "data-testid": "playground-lane-select" }}
              >
                <MenuItem value="stable">
                  Stable (
                  {deployment?.liveRevision || deployment?.revision || "—"})
                </MenuItem>
                {hasCanary && (
                  <MenuItem value="canary">
                    Canary ({deployment.canary.canaryRevision || "staged"})
                  </MenuItem>
                )}
              </TextField>
              <ConnectedModelSelect
                value={connectedKey}
                onChange={(key) => {
                  setConnectedKey(key);
                  connectedRun.reset();
                }}
                groups={groupedByProvider}
                noneLabel="Off · use the deployment"
                testId="playground-connected-select"
                sx={{ minWidth: 220 }}
              />
              <Button
                size="small"
                type="submit"
                variant="contained"
                color="primary"
                disabled={
                  !prompt.trim() ||
                  (connectedModel
                    ? connectedRun.running
                    : !isHealthy || running)
                }
                data-testid="playground-invoke-btn"
              >
                {connectedModel
                  ? connectedRun.running
                    ? "Running…"
                    : "Run test"
                  : running
                    ? "Running…"
                    : "Stream run"}
              </Button>
            </Box>
            {connectedModel ? (
              <Typography
                typography="s3"
                color="text.secondary"
                data-testid="playground-connected-note"
              >
                {`Sends your prompt to ${connectedModel.providerLabel} · ${connectedModel.displayName} through your connected accounts. The deployed agent's tools and memory aren't part of this run.`}
              </Typography>
            ) : connectedModels.length === 0 ? (
              <Typography typography="s3" color="text.secondary">
                Connect an AI account to test with it here.{" "}
                <Box
                  component={inRouter ? RouterLink : "a"}
                  href={CONNECTED_ACCOUNTS_MANAGE_PATH}
                  sx={{ color: "primary.main" }}
                >
                  Connected Accounts →
                </Box>
              </Typography>
            ) : null}
            <TextField
              size="small"
              multiline
              minRows={2}
              placeholder="Enter a prompt to invoke this deployment…"
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              disabled={!connectedModel && !isHealthy}
              InputProps={{ sx: { px: 1.5, py: 1 } }}
              inputProps={{
                "aria-label": "Playground prompt",
                "data-testid": "playground-prompt-input",
              }}
            />
            {invokeError && (
              <Alert severity="error" data-testid="playground-invoke-error">
                {invokeError}
              </Alert>
            )}
            {connectedModel && (connectedRun.running || connectedRun.result) ? (
              <Box data-testid="playground-connected-output">
                {connectedRun.running ? (
                  <Typography typography="s2" color="text.secondary">
                    Running on your connected account…
                  </Typography>
                ) : (
                  <ConnectedAccountTestResult result={connectedRun.result} />
                )}
              </Box>
            ) : run ? (
              <Box
                data-testid="playground-output"
                sx={{
                  p: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  bgcolor: "background.default",
                }}
              >
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ mb: 0.5 }}
                >
                  {run.runId} · revision {run.revision} ({run.lane}) ·{" "}
                  {run.latencyMs} ms
                </Typography>
                <Typography typography="s2" sx={{ whiteSpace: "pre-wrap" }}>
                  {run.output}
                </Typography>
              </Box>
            ) : (
              <Box
                data-testid="playground-output"
                sx={{
                  p: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  bgcolor: "background.default",
                }}
              >
                <Typography typography="s3" color="text.secondary">
                  {isHealthy
                    ? "Send a prompt to stream a live run from this deployment."
                    : "Start or deploy a healthy revision to test in Playground."}
                </Typography>
              </Box>
            )}
          </Box>

          {/* Right: Live traceAI spans & evals */}
          {connectedModel ? (
            <Box
              data-testid="playground-connected-trace-note"
              sx={{
                p: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                bgcolor: "background.default",
              }}
            >
              <Typography typography="s2" fontWeight={600} sx={{ mb: 0.5 }}>
                Connected Account test
              </Typography>
              <Typography typography="s3" color="text.secondary">
                traceAI spans and eval grades come from deployment runs. Switch
                the selector off to run the deployed agent.
              </Typography>
            </Box>
          ) : (
            <Box
              data-testid="playground-trace-pane"
              sx={{
                display: "flex",
                p: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                bgcolor: "background.default",
                flexDirection: "column",
                gap: 1.25,
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  flexWrap: "wrap",
                  gap: 0.75,
                }}
              >
                <Typography typography="s2" fontWeight={600}>
                  traceAI live spans
                </Typography>
                {run && (run.tokensIn !== null || run.tokensOut !== null) && (
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {run.tokensIn ?? 0} in / {run.tokensOut ?? 0} out tokens
                  </Typography>
                )}
              </Box>
              {run?.spans?.length > 0 ? (
                <Box
                  sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
                >
                  {run.spans.map((span) => (
                    <Box
                      key={span.name}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 1,
                      }}
                    >
                      <Typography
                        typography="s3"
                        sx={{ fontFamily: "monospace" }}
                      >
                        {span.name}
                      </Typography>
                      <Typography
                        typography="s3"
                        color="text.secondary"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        {span.ms} ms
                      </Typography>
                    </Box>
                  ))}
                </Box>
              ) : (
                <Typography typography="s3" color="text.secondary">
                  {run
                    ? "No trace spans returned for this invocation."
                    : "Run a live request to inspect real traceAI spans and token usage."}
                </Typography>
              )}
              {run?.evals && (
                <Box
                  sx={{
                    pt: 1,
                    borderTop: "1px solid",
                    borderColor: "divider",
                    display: "flex",
                    gap: 2,
                    flexWrap: "wrap",
                  }}
                >
                  {Object.entries(run.evals).map(([key, val]) => (
                    <Typography
                      key={key}
                      typography="s3"
                      color="success.main"
                      fontWeight={600}
                    >
                      {key}:{" "}
                      {typeof val === "number"
                        ? `${(val * 100).toFixed(0)}%`
                        : String(val)}
                    </Typography>
                  ))}
                </Box>
              )}
            </Box>
          )}
        </Box>
      </Section>

      {/* Protocol Surfaces (/mcp, /a2a, SSE) */}
      {endpoints.length > 0 && (
        <Section variant="panel" title="Protocol endpoints (/mcp · /a2a · SSE)">
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
            {endpoints.map((ep) => (
              <Box
                key={ep.key}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 1,
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography typography="s3" fontWeight={600}>
                    {ep.label}
                  </Typography>
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
                  >
                    {ep.url}
                  </Typography>
                </Box>
                <Button
                  size="small"
                  variant="text"
                  color="inherit"
                  onClick={() => handleCopy(ep.key, ep.url)}
                >
                  {copiedKey === ep.key ? "Copied" : "Copy"}
                </Button>
              </Box>
            ))}
          </Box>
        </Section>
      )}
    </Box>
  );
}

LivePlaygroundPanel.propTypes = {
  deployment: PropTypes.object.isRequired,
};
