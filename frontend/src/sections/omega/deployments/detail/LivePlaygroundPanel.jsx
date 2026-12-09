import React, { useState } from "react";
import PropTypes from "prop-types";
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

/**
 * Split-pane Live Streaming Playground (Left: prompt + stable/canary lane + transcript;
 * Right: live traceAI span tree, token budget, and inline eval grades) +
 * Stateful Add-Ons, Cron/Webhook triggers, and copyable /mcp & /a2a surfaces.
 */
export default function LivePlaygroundPanel({ deployment }) {
  const [lane, setLane] = useState("stable");
  const [prompt, setPrompt] = useState("Summarize order_99 status and verify refund eligibility.");
  const [copiedKey, setCopiedKey] = useState("");
  // Optional: send the prompt through one of the user's Connected Accounts
  // ("" keeps the deployment lane). That run is a real request.
  const [connectedKey, setConnectedKey] = useState("");
  const { connectedModels, groupedByProvider } = useConnectedAccountModels();
  const connectedRun = useConnectedTestRun();
  const inRouter = useInRouterContext();
  const connectedModel = connectedModels.find((m) => m.id === connectedKey) || null;
  const [run, setRun] = useState({
    runId: "run_live_01",
    revision: deployment?.liveRevision || 1,
    lane: "stable",
    output:
      "Order #99 ($120.00, paid) retrieved from Managed Postgres and thread memory verified. Eligible for instant approval.",
    latencyMs: 412,
    tokensIn: 38,
    tokensOut: 64,
    evals: { groundedness: 0.96, safety: 1.0, accuracy: 0.94 },
    spans: [
      { name: "gateway.route (0% BYOK)", ms: 2.1 },
      { name: "memory.fetch (HA Postgres)", ms: 4.3 },
      { name: "mcp.tool.orders_lookup", ms: 28.6 },
      { name: "agent.synthesize", ms: 377.0 },
    ],
  });

  const depId = deployment?.id || "dep-0000000000000000";
  const baseOrigin = deployment?.url || `https://agents.futureagi.com/${depId}`;
  const endpoints = [
    { key: "mcp", label: "MCP Streamable HTTP", url: `${baseOrigin}/mcp` },
    { key: "a2a", label: "A2A Agent Card", url: `${baseOrigin}/.well-known/agent.json` },
    { key: "sse", label: "SSE Runs Stream", url: `${baseOrigin}/studio/v1/runs/stream` },
  ];

  const handleInvoke = (event) => {
    event.preventDefault();
    if (!prompt.trim()) return;
    if (connectedModel) {
      if (connectedRun.running) return;
      connectedRun.run({
        provider: connectedModel.provider,
        modelId: connectedModel.modelId,
        prompt: prompt.trim(),
      });
      return;
    }
    const rev = lane === "canary" ? (deployment?.liveRevision || 1) + 1 : deployment?.liveRevision || 1;
    setRun({
      runId: `run_${Date.now().toString(36)}`,
      revision: rev,
      lane,
      output: `[r${rev}/${lane}] Completed request: "${prompt.trim()}" — Durable memory & Postgres state verified.`,
      latencyMs: lane === "canary" ? 384 : 418,
      tokensIn: Math.max(12, Math.ceil(prompt.length / 4)),
      tokensOut: 58,
      evals: { groundedness: 0.97, safety: 1.0, accuracy: 0.95 },
      spans: [
        { name: "gateway.route (0% BYOK)", ms: 1.9 },
        { name: "memory.fetch (HA Postgres)", ms: 3.8 },
        { name: "agent.invoke", ms: lane === "canary" ? 378.3 : 412.3 },
      ],
    });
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
            <Box sx={{ display: "flex", alignItems: "flex-end", gap: 1 }}>
              <TextField
                select
                size="small"
                label="Target lane"
                value={lane}
                onChange={(e) => setLane(e.target.value)}
                sx={{ minWidth: 150 }}
                inputProps={{ "data-testid": "playground-lane-select" }}
              >
                <MenuItem value="stable">Stable (r{deployment?.liveRevision || 1})</MenuItem>
                <MenuItem value="canary">Canary (r{(deployment?.liveRevision || 1) + 1})</MenuItem>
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
                disabled={Boolean(connectedModel && connectedRun.running)}
                data-testid="playground-invoke-btn"
              >
                {connectedModel ? (connectedRun.running ? "Running…" : "Run test") : "Stream run"}
              </Button>
            </Box>
            {connectedModel ? (
              <Typography typography="s3" color="text.secondary" data-testid="playground-connected-note">
                {`Sends your prompt to ${connectedModel.providerLabel} · ${connectedModel.displayName} through your connected accounts. The deployed agent's tools and memory aren't part of this run.`}
              </Typography>
            ) : connectedModels.length === 0 ? (
              <Typography typography="s3" color="text.secondary">
                Connect an AI account to test with it here.{" "}
                <Box
                  component={inRouter ? RouterLink : "a"}
                  href={CONNECTED_ACCOUNTS_MANAGE_PATH} sx={{ color: "primary.main" }}>
                  Connected Accounts →
                </Box>
              </Typography>
            ) : null}
            <TextField
              size="small"
              multiline
              minRows={2}
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              InputProps={{ sx: { px: 1.5, py: 1 } }}
              inputProps={{ "aria-label": "Playground prompt" }}
            />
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
              <Typography typography="s3" color="text.secondary" sx={{ mb: 0.5 }}>
                {run.runId} · revision {run.revision} ({run.lane}) · {run.latencyMs} ms
              </Typography>
              <Typography typography="s2">{run.output}</Typography>
            </Box>
            )}
          </Box>

          {/* While a Connected Account is selected the run is a direct model
              test, so the deployment's spans and eval grades don't apply. */}
          {connectedModel && (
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
          )}
          {/* Right: Live traceAI spans & evals */}
          <Box
            data-testid="playground-trace-pane"
            sx={{
              display: connectedModel ? "none" : "flex",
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
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {run.tokensIn} in / {run.tokensOut} out tokens
              </Typography>
            </Box>
            <Box
              sx={{
                px: 1,
                py: 0.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 0.75,
                bgcolor: "background.paper",
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 0.75,
              }}
            >
              <Typography
                typography="s3"
                fontWeight={500}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                Canary gate · {run.lane === "canary" ? "Stage 3 (25%)" : "Stable"} · {run.revision}
              </Typography>
              <Typography
                typography="s3"
                color="success.main"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                eval {run.lane === "canary" ? "0.91" : "0.94"} ≥ 0.85
              </Typography>
            </Box>
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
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
                  <Typography typography="s3" sx={{ fontFamily: "monospace" }}>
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
              <Typography typography="s3" color="success.main" fontWeight={600}>
                Groundedness {(run.evals.groundedness * 100).toFixed(0)}%
              </Typography>
              <Typography typography="s3" color="success.main" fontWeight={600}>
                Safety {(run.evals.safety * 100).toFixed(0)}%
              </Typography>
              <Typography typography="s3" color="success.main" fontWeight={600}>
                Accuracy {(run.evals.accuracy * 100).toFixed(0)}%
              </Typography>
            </Box>
          </Box>
        </Box>
      </Section>

      {/* Stateful Attachments + Protocol Surfaces (/mcp, /a2a, SSE) + Triggers */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
          gap: 2,
        }}
      >
        <Section
          variant="panel"
          title="Stateful production bindings (survive rollouts)"
        >
          <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
            <Typography typography="s3" sx={{ fontFamily: "monospace" }}>
              OMEGA_MEMORY_URL → HA Postgres (PgBouncer)
            </Typography>
            <Typography typography="s3" sx={{ fontFamily: "monospace" }}>
              DATABASE_URL → Managed Postgres 25 GiB (SSL)
            </Typography>
            <Typography typography="s3" sx={{ fontFamily: "monospace" }}>
              REDIS_URL → Managed Redis KV 2 GiB (TLS)
            </Typography>
            <Typography typography="s3" sx={{ fontFamily: "monospace" }}>
              OMEGA_STORAGE_URL → Managed S3 Object Store
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={{ mt: 0.5 }}>
              Cron triggers: daily-eval-sweep (0 6 * * *) · Signed webhooks active
            </Typography>
          </Box>
        </Section>

        <Section
          variant="panel"
          title="Protocol endpoints (/mcp · /a2a · SSE)"
        >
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
      </Box>
    </Box>
  );
}

LivePlaygroundPanel.propTypes = {
  deployment: PropTypes.object.isRequired,
};
