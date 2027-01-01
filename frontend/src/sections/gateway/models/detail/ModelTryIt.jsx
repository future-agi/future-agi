import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { CustomTabs } from "src/components/tabs/tabs";
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  DialogActions,
  DialogContent,
  DialogTitle,
  Fade,
  FormControlLabel,
  Slider,
  Switch,
  Tab,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";

import { ClosableDialog } from "src/components/custom-dialog";
import {
  gatewayTestBody,
  sendGatewayTest,
  streamGatewayTest,
  testsUnavailable,
} from "../../components/gateway-test-request";
import { GATEWAY_VIEWER_TRY_REASON } from "../../constants/gatewayAdmin";
import { useGatewayReadOnly } from "../../hooks/useGatewayReadOnly";
import { GATEWAY_MONO } from "../../utils/fonts";
import { FIELD_ROW_KEEP, fieldRowSx } from "../../components/frame/fieldRow";
import {
  buildModelQuickstartSnippets,
  ProviderLogoBadge,
} from "./providerBrand";
import {
  ThinkingLevelPill,
  UnifiedModelPicker,
  resolveModelReasoningCapabilities,
  sanitizeReasoningEffort,
} from "src/components/model-picker";
import GatewayEndpointAlert from "./GatewayEndpointAlert";
import {
  isPlaceholderEndpoint,
  resolveModelEndpoint,
} from "./endpointResolver";
import { ACCESS } from "../catalogRows";
import { extractGatewayModelPricing } from "../orgServed";

const STARTER_PROMPTS = [
  {
    id: "optimize-code",
    label: "Explain & optimize code",
    tools: false,
    prompt:
      "Optimize this Python function to O(n) and explain why in 3 concise bullet points:\n\ndef has_dup(nums):\n    for i in range(len(nums)):\n        for j in range(i + 1, len(nums)):\n            if nums[i] == nums[j]: return True\n    return False",
  },
  {
    id: "tool-call",
    label: "Live JSON tool call",
    tools: true,
    prompt:
      "What is the current weather in Tokyo in celsius? Call the get_weather tool with the right JSON arguments.",
  },
  {
    id: "reasoning",
    label: "Multi-step reasoning",
    tools: false,
    prompt:
      "A distributed cache has 3 shards with 99.9% uptime each. A read needs 1 shard; a write needs a quorum of 2. Compare read vs write availability step-by-step.",
  },
  {
    id: "json-extract",
    label: "Structured JSON extract",
    tools: false,
    prompt:
      'Extract clean JSON with keys {customer, plan, mrr_usd, risk_level, next_action} from: "Acme Robotics (Enterprise Annual, $18,500/mo) flagged 502 latency spikes in us-central1 and wants an SRE review by Friday." Return JSON only.',
  },
];

const TEMPERATURE_RESTING_POSITION = 1;

export const createTryState = () => ({
  prompt: "",
  system: "You are a concise, expert AI engineering assistant.",
  temperature: null,
  maxTokens: 1024,
  reasoningEffort: null,
  toolsEnabled: false,
  compareEnabled: false,
  compareModelId: "",
  showControls: false,
  runs: {},
});

function sanitizeTryErrorMessage(raw, fallback = "Gateway request failed.") {
  const text = String(raw || "").trim();
  if (!text) return fallback;
  if (/<\s*(?:!doctype|html|head|body)\b/i.test(text)) {
    const titleMatch = /<title[^>]*>([^<]+)<\/title>/i.exec(text);
    const title = titleMatch?.[1]?.trim();
    return title ? `Gateway playground request failed (${title}).` : fallback;
  }
  return text;
}

function resolveModelRatePerMillion(row, side) {
  const extracted = extractGatewayModelPricing(row?.model)[side];
  if (extracted != null) return extracted;
  const m = row?.model || {};
  const direct = side === "input" ? row?.input : row?.output;
  if (direct != null && direct !== "" && Number.isFinite(Number(direct))) {
    return Number(direct);
  }
  const perToken = side === "input" ? m.prices?.prompt : m.prices?.completion;
  if (
    perToken != null &&
    perToken !== "" &&
    Number.isFinite(Number(perToken))
  ) {
    return Number(perToken) * 1e6;
  }
  return null;
}

function estimateCost(inTok, outTok, inputPerM, outputPerM) {
  if (
    inTok == null ||
    outTok == null ||
    inputPerM == null ||
    outputPerM == null ||
    !Number.isFinite(inTok) ||
    !Number.isFinite(outTok) ||
    !Number.isFinite(inputPerM) ||
    !Number.isFinite(outputPerM)
  ) {
    return "—";
  }
  const cost = (inTok / 1e6) * inputPerM + (outTok / 1e6) * outputPerM;
  if (!Number.isFinite(cost) || cost <= 0) return "$0.0000";
  return cost < 0.0001 ? "<$0.0001" : `$${cost.toFixed(4)}`;
}

export const SAMPLE_WEATHER_TOOL = {
  type: "function",
  function: {
    name: "get_weather",
    description: "Get the current weather in a given location.",
    parameters: {
      type: "object",
      properties: {
        location: {
          type: "string",
          description: "City and country, e.g. Tokyo, Japan",
        },
        unit: {
          type: "string",
          enum: ["celsius", "fahrenheit"],
        },
      },
      required: ["location"],
    },
  },
};

async function streamModelResponse({
  gatewayId,
  modelId,
  prompt,
  system,
  temperature,
  maxTokens,
  reasoningEffort = null,
  toolsEnabled = false,
  stream = true,
  signal,
  onUpdate,
}) {
  if (!gatewayId) {
    throw new Error("No gateway is configured for this workspace.");
  }
  const startedAt = performance.now();
  let firstTokenAt = null;
  let content = "";
  let thinking = "";
  let actualModel = modelId;
  let usage = null;
  const toolCallsMap = new Map();

  const body = gatewayTestBody({
    prompt,
    model: modelId,
    systemPrompt: system,
    params: {
      temperature,
      max_tokens: maxTokens,
    },
    ...(toolsEnabled
      ? { tools: [SAMPLE_WEATHER_TOOL], toolChoice: "auto" }
      : {}),
  });
  if (reasoningEffort) {
    body.reasoning_effort = reasoningEffort;
  }

  const emit = (streaming, extra = {}) => {
    const now = performance.now();
    const elapsedSec = Math.max(
      0.05,
      (now - (firstTokenAt ?? startedAt)) / 1000,
    );
    const inTok = Number.isFinite(usage?.prompt_tokens)
      ? usage.prompt_tokens
      : null;
    const outTok = Number.isFinite(usage?.completion_tokens)
      ? usage.completion_tokens
      : null;
    const tokPerSec =
      firstTokenAt && Number.isFinite(outTok) && outTok > 0
        ? Number((outTok / elapsedSec).toFixed(1))
        : null;
    onUpdate({
      streaming,
      model: actualModel,
      content,
      thinking,
      toolCalls: [...toolCallsMap.entries()]
        .sort(([a], [b]) => a - b)
        .map(([, tc]) => tc),
      ttftMs: firstTokenAt
        ? Math.round(firstTokenAt - startedAt)
        : extra.ttftMs ?? null,
      totalMs: Math.round(now - startedAt),
      tokPerSec,
      inputTokens: inTok,
      outputTokens: outTok,
      error: null,
      ...extra,
    });
  };

  const applyResult = (result) => {
    const statusCode = Number(result?.status_code);
    const resultBody = result?.body || {};
    if (
      (Number.isFinite(statusCode) && statusCode >= 400) ||
      resultBody.error
    ) {
      const msg =
        resultBody?.error?.message ||
        result?.message ||
        result?.detail ||
        `Gateway request failed (${statusCode || "error"})`;
      throw new Error(msg);
    }
    if (!firstTokenAt) firstTokenAt = performance.now();
    if (resultBody.model) actualModel = resultBody.model;
    const msg = resultBody.choices?.[0]?.message || {};
    if (!content && typeof msg.content === "string") {
      content = msg.content;
    } else if (!content && typeof resultBody.output === "string") {
      content = resultBody.output;
    }
    if (Array.isArray(msg.tool_calls)) {
      msg.tool_calls.forEach((tc, i) => toolCallsMap.set(i, tc));
    }
    if (resultBody.usage) {
      usage = resultBody.usage;
    }
  };

  emit(true);

  if (!stream) {
    const result = await sendGatewayTest(gatewayId, body);
    applyResult(result);
    emit(false);
    return;
  }

  let processed = 0;
  let streamError = null;
  const consumeEvents = (events) => {
    if (!Array.isArray(events)) return;
    while (processed < events.length) {
      const { event, data } = events[processed];
      processed += 1;
      if (!data) continue;
      if (event === "error") {
        streamError = new Error(
          data?.message || data?.error?.message || "Gateway stream error.",
        );
        return;
      }
      if (event === "result") {
        try {
          applyResult(data);
        } catch (err) {
          streamError = err;
          return;
        }
        emit(true);
        continue;
      }
      if (event === "delta") {
        const piece =
          typeof data?.content === "string"
            ? data.content
            : typeof data?.delta === "string"
              ? data.delta
              : null;
        let touched = false;
        if (typeof data?.reasoning === "string" && data.reasoning) {
          if (!firstTokenAt) firstTokenAt = performance.now();
          thinking += data.reasoning;
          touched = true;
        }
        if (piece) {
          if (!firstTokenAt) firstTokenAt = performance.now();
          content += piece;
          touched = true;
        }
        if (Array.isArray(data?.tool_calls)) {
          if (!firstTokenAt) firstTokenAt = performance.now();
          data.tool_calls.forEach((tc, pos) => {
            const idx = Number.isInteger(tc?.index) ? tc.index : pos;
            const prev = toolCallsMap.get(idx) || {
              id: tc?.id || `call_${idx}`,
              type: tc?.type || "function",
              function: { name: "", arguments: "" },
            };
            toolCallsMap.set(idx, {
              ...prev,
              id: tc?.id || prev.id,
              type: tc?.type || prev.type,
              function: {
                name: prev.function.name + (tc?.function?.name || ""),
                arguments:
                  prev.function.arguments + (tc?.function?.arguments || ""),
              },
            });
          });
          touched = true;
        }
        if (touched) {
          emit(true);
          continue;
        }
      }
      if (data.usage) usage = data.usage;
      if (data.model) actualModel = data.model;
      const delta = data.choices?.[0]?.delta;
      if (delta?.content) {
        if (!firstTokenAt) firstTokenAt = performance.now();
        content += delta.content;
        emit(true);
      }
      if (Array.isArray(delta?.tool_calls)) {
        if (!firstTokenAt) firstTokenAt = performance.now();
        delta.tool_calls.forEach((tc, pos) => {
          const idx = Number.isInteger(tc?.index) ? tc.index : pos;
          const prev = toolCallsMap.get(idx) || {
            id: tc?.id || `call_${idx}`,
            type: tc?.type || "function",
            function: { name: "", arguments: "" },
          };
          toolCallsMap.set(idx, {
            ...prev,
            id: tc?.id || prev.id,
            type: tc?.type || prev.type,
            function: {
              name: prev.function.name + (tc?.function?.name || ""),
              arguments:
                prev.function.arguments + (tc?.function?.arguments || ""),
            },
          });
        });
        emit(true);
      }
    }
  };

  const finalEvents = await streamGatewayTest(gatewayId, body, {
    signal,
    onEvents: consumeEvents,
  });
  consumeEvents(finalEvents);
  if (streamError) throw streamError;
  emit(false);
}

function TelemetryBar({ run, inputPerM, outputPerM }) {
  if (!run || run.error) return null;
  const cost = estimateCost(
    run.inputTokens,
    run.outputTokens,
    inputPerM,
    outputPerM,
  );
  const tokensText =
    run.inputTokens != null || run.outputTokens != null
      ? `${run.inputTokens ?? 0} in / ${run.outputTokens ?? 0} out`
      : "—";
  const items = [
    { label: "TTFT", value: run.ttftMs != null ? `${run.ttftMs} ms` : "—" },
    { label: "Speed", value: run.tokPerSec ? `${run.tokPerSec} tok/s` : "—" },
    { label: "Tokens", value: tokensText },
    { label: "Est. Cost", value: cost },
  ];
  return (
    <Box
      data-testid="try-telemetry-bar"
      sx={{
        px: 1.5,
        py: 0.75,
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 2,
        borderTop: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      {items.map((item) => (
        <Box
          key={item.label}
          sx={{ display: "inline-flex", alignItems: "baseline", gap: 0.6 }}
        >
          <Typography typography="s3" color="text.secondary">
            {item.label}
          </Typography>
          <Typography
            typography="s3"
            fontWeight={600}
            color="text.primary"
            sx={{
              fontFamily: GATEWAY_MONO,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {item.value}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

TelemetryBar.propTypes = {
  run: PropTypes.object,
  inputPerM: PropTypes.number,
  outputPerM: PropTypes.number,
};

// The seconds show that a silent model is being waited for, not a stuck page.
function WaitingText({ thinking }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setSeconds((n) => n + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      sx={{ fontVariantNumeric: "tabular-nums" }}
    >
      {thinking ? "The model is thinking" : "Waiting for the model"}… {seconds}{" "}
      s
    </Typography>
  );
}

WaitingText.propTypes = { thinking: PropTypes.bool };

function ResponsePane({
  modelId,
  modelName,
  vendor,
  run,
  inputPerM,
  outputPerM,
  testId,
}) {
  return (
    <Box
      data-testid={testId}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        minHeight: 240,
      }}
    >
      {/* Model pane header */}
      <Box
        sx={{
          px: 1.75,
          py: 1.125,
          borderBottom: "1px solid",
          borderColor: "divider",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Box
          sx={{ display: "flex", alignItems: "center", gap: 1, minWidth: 0 }}
        >
          <ProviderLogoBadge vendor={vendor} modelId={modelId} size={26} />
          <Box sx={{ minWidth: 0 }}>
            <Typography typography="s2" fontWeight={600} noWrap>
              {modelName || modelId}
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ fontFamily: GATEWAY_MONO }}
              noWrap
            >
              {run?.model && run.model !== modelId
                ? `${modelId} → ${run.model}`
                : modelId}
            </Typography>
          </Box>
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            flexShrink: 0,
          }}
        >
          {run?.streaming && (
            <Chip size="small" variant="outlined" label="Streaming…" />
          )}
          {run && !run.streaming && !run.error && (
            <Chip
              size="small"
              variant="outlined"
              label={`${run.totalMs} ms`}
              sx={{ fontFamily: GATEWAY_MONO }}
            />
          )}
        </Box>
      </Box>

      {/* Above the scrolled text, so that a long answer does not hide it. What
          arrived before the error stays. */}
      {run?.error && (
        <Alert severity="error" sx={{ mx: 2, mt: 2 }}>
          {run.error}
        </Alert>
      )}

      {/* Body */}
      <Box sx={{ p: 2, flex: 1, overflowY: "auto", maxHeight: 420 }}>
        {!run ? (
          <Box
            sx={{
              height: "100%",
              minHeight: 140,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              textAlign: "center",
            }}
          >
            <Typography typography="s2" color="text.secondary">
              Click any starter prompt above or type a message below to stream a
              live response.
            </Typography>
          </Box>
        ) : (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            {run.thinking && (
              <Box component="details" data-testid="try-thinking">
                <Typography
                  component="summary"
                  typography="s2"
                  color="text.secondary"
                  sx={{ cursor: "pointer" }}
                >
                  Thinking
                </Typography>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{
                    mt: 0.75,
                    whiteSpace: "pre-wrap",
                    overflowWrap: "anywhere",
                  }}
                >
                  {run.thinking}
                </Typography>
              </Box>
            )}
            {run.content ? (
              <Typography
                typography="s1"
                sx={{
                  whiteSpace: "pre-wrap",
                  overflowWrap: "anywhere",
                  lineHeight: 1.65,
                }}
              >
                {run.content}
                {run.streaming && (
                  <Box
                    component="span"
                    sx={{
                      display: "inline-block",
                      width: 7,
                      height: 15,
                      ml: 0.5,
                      verticalAlign: "text-bottom",
                      bgcolor: "primary.main",
                    }}
                  />
                )}
              </Typography>
            ) : run.streaming ? (
              <WaitingText thinking={Boolean(run.thinking)} />
            ) : null}

            {Array.isArray(run.toolCalls) && run.toolCalls.length > 0 && (
              <Box
                data-testid="try-tool-calls"
                sx={{
                  borderRadius: 1.25,
                  border: "1px solid",
                  borderColor: "divider",
                  overflow: "hidden",
                }}
              >
                <Box
                  sx={{
                    px: 1.5,
                    py: 0.75,
                    bgcolor: "background.neutral",
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Typography typography="s3" fontWeight="fontWeightMedium">
                    Parsed tool calls ({run.toolCalls.length})
                  </Typography>
                </Box>
                <Box
                  component="pre"
                  sx={{
                    m: 0,
                    p: 1.5,
                    bgcolor: "background.neutral",
                    color: "text.primary",
                    typography: "s3",
                    fontFamily: GATEWAY_MONO,
                    overflowX: "auto",
                  }}
                >
                  {JSON.stringify(
                    run.toolCalls.map((tc) => {
                      let parsedArgs = tc.function?.arguments;
                      try {
                        parsedArgs = JSON.parse(tc.function?.arguments || "{}");
                      } catch {
                        // keep partial JSON while streaming
                      }
                      return {
                        id: tc.id,
                        name: tc.function?.name,
                        arguments: parsedArgs,
                      };
                    }),
                    null,
                    2,
                  )}
                </Box>
              </Box>
            )}
          </Box>
        )}
      </Box>

      <TelemetryBar run={run} inputPerM={inputPerM} outputPerM={outputPerM} />
    </Box>
  );
}

ResponsePane.propTypes = {
  modelId: PropTypes.string.isRequired,
  modelName: PropTypes.string,
  vendor: PropTypes.string,
  run: PropTypes.object,
  inputPerM: PropTypes.number,
  outputPerM: PropTypes.number,
  testId: PropTypes.string,
};

function injectReasoningEffortIntoSnippets(snippets, reasoningEffort) {
  if (!reasoningEffort || !snippets) return snippets;
  const level = JSON.stringify(reasoningEffort);
  return {
    ...snippets,
    curl: snippets.curl
      ? {
          ...snippets.curl,
          code: snippets.curl.code.replace(
            /("stream":\s*(?:true|false))/,
            `$1,\n    "reasoning_effort": ${level}`,
          ),
        }
      : snippets.curl,
    python: snippets.python
      ? {
          ...snippets.python,
          code: snippets.python.code.replace(
            /(stream=(?:True|False),)/,
            `$1\n    reasoning_effort=${level},`,
          ),
        }
      : snippets.python,
    typescript: snippets.typescript
      ? {
          ...snippets.typescript,
          code: snippets.typescript.code.replace(
            /(stream:\s*(?:true|false),)/,
            `$1\n  reasoning_effort: ${level},`,
          ),
        }
      : snippets.typescript,
  };
}

function ViewApiModal({
  open,
  onClose,
  modelId,
  baseUrl,
  endpoint: endpointProp,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
  prompt,
  system,
  temperature,
  maxTokens,
  reasoningEffort,
  onUseRequest,
}) {
  const [lang, setLang] = useState("curl");
  const [copied, setCopied] = useState(false);
  const resolvedEndpoint = resolveModelEndpoint({
    endpoint: endpointProp,
    baseUrl,
    hosted,
    deploymentModeConfirmed,
  });
  const showEndpointHint = isPlaceholderEndpoint(resolvedEndpoint);
  const snippets = injectReasoningEffortIntoSnippets(
    buildModelQuickstartSnippets({
      modelId,
      baseUrl: resolvedEndpoint.url,
      prompt: prompt || STARTER_PROMPTS[0].prompt,
      systemPrompt: system,
      temperature,
      maxTokens,
    }),
    reasoningEffort,
  );
  const current = snippets[lang] || snippets.curl;

  const copy = () => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(current.code).catch(() => {});
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1600);
  };

  return (
    <ClosableDialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle>
        <Typography typography="m1">View API request</Typography>
        <Typography typography="s3" color="text.secondary">
          Exact runnable request matching your current Playground prompt and
          controls.
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ pt: 0 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            borderBottom: "1px solid",
            borderColor: "divider",
            mb: 1.5,
          }}
        >
          {/* The row's own line runs under the Copy button too, so the
              tabs drop the theme's rail instead of doubling it. */}
          <CustomTabs
            value={lang}
            onChange={(_, v) => setLang(v)}
            sx={{ boxShadow: "none" }}
          >
            <Tab value="curl" label="cURL" />
            <Tab value="python" label="Python" />
            <Tab value="typescript" label="TypeScript" />
          </CustomTabs>
          <Button size="small" variant="outlined" onClick={copy}>
            {copied ? "Copied!" : "Copy"}
          </Button>
        </Box>
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 2,
            borderRadius: 1.25,
            bgcolor: "background.neutral",
            color: "text.primary",
            typography: "s3",
            fontFamily: GATEWAY_MONO,
            lineHeight: 1.6,
            overflowX: "auto",
            maxHeight: 400,
          }}
        >
          {current.code}
        </Box>
        {showEndpointHint && (
          <Box sx={{ mt: 1.25 }}>
            <GatewayEndpointAlert
              endpoint={resolvedEndpoint}
              reportedBaseUrl={reportedBaseUrl ?? baseUrl}
              deploymentModeConfirmed={deploymentModeConfirmed}
              testId="view-api-endpoint-note"
            />
          </Box>
        )}
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="view-api-key-hint"
          sx={{ mt: 1.25 }}
        >
          Set{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            AGENTCC_API_KEY
          </Box>{" "}
          to a gateway key (starts with{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            sk-agentcc-
          </Box>
          ) from Gateway keys.
        </Typography>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {onUseRequest && (
          <Button
            onClick={() => {
              onUseRequest({
                model: modelId,
                messages: [
                  ...(system?.trim()
                    ? [{ role: "system", content: system.trim() }]
                    : []),
                  {
                    role: "user",
                    content: prompt || STARTER_PROMPTS[0].prompt,
                  },
                ],
                stream: true,
                temperature,
                max_tokens: maxTokens,
                ...(reasoningEffort
                  ? { reasoning_effort: reasoningEffort }
                  : {}),
              });
              onClose();
            }}
            variant="contained"
            color="primary"
            size="small"
          >
            Open in API tab
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

ViewApiModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  modelId: PropTypes.string.isRequired,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
  prompt: PropTypes.string,
  system: PropTypes.string,
  temperature: PropTypes.number,
  maxTokens: PropTypes.number,
  reasoningEffort: PropTypes.string,
  onUseRequest: PropTypes.func,
};

export default function ModelTryIt({
  row,
  gatewayId,
  baseUrl,
  endpoint,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
  state,
  onStateChange,
  onOpenApi,
  onUseRequest,
  delegatedPlaygroundAvailable,
  catalogRows = [],
}) {
  const [localState, setLocalState] = useState(createTryState);
  const current = state || localState;
  const setState = onStateChange || setLocalState;
  const patch = useCallback(
    (next) => setState((prev) => ({ ...prev, ...next })),
    [setState],
  );

  const [apiModalOpen, setApiModalOpen] = useState(false);
  const [lastPrompt, setLastPrompt] = useState("");
  const controllersRef = useRef([]);

  const compareOptions = useMemo(() => {
    const map = new Map();
    (Array.isArray(catalogRows) ? catalogRows : []).forEach((r) => {
      if (!r?.id || r.id === row.id || map.has(r.id)) return;
      if (r.access === ACCESS.NONE || r.access === ACCESS.UNKNOWN) return;
      if (r.providerAccessState && r.providerAccessState !== "ready") return;
      map.set(r.id, {
        id: r.id,
        model_name: r.id,
        label: r.name || r.id,
        name: r.name || r.id,
        vendor: r.vendorName || r.id.split("/")[0],
        providers: r.vendor || r.vendorName || r.id.split("/")[0],
        is_available: true,
        supports_reasoning: r.model?.supports_reasoning,
        reasoning_levels: r.model?.reasoning_levels,
        supported_parameters: r.model?.supported_parameters,
        inputPerM: resolveModelRatePerMillion(r, "input"),
        outputPerM: resolveModelRatePerMillion(r, "output"),
      });
    });
    return [...map.values()];
  }, [catalogRows, row.id]);

  const compareModel =
    compareOptions.find((m) => m.id === current.compareModelId) ||
    compareOptions[0];
  const showCompareSelect = Boolean(current.compareEnabled && compareModel);

  const primaryReasoningCaps = useMemo(
    () =>
      resolveModelReasoningCapabilities(
        row?.model
          ? { ...row.model, model_name: row.model.model_name || row.id }
          : row?.id,
        {
          supportedParameters: row?.model?.supported_parameters,
        },
      ),
    [row?.id, row?.model],
  );

  const primaryRun = current.runs?.[row.id] || null;
  const compareRun = compareModel
    ? current.runs?.[compareModel.id] || null
    : null;
  const isRunning = Boolean(primaryRun?.streaming || compareRun?.streaming);

  const stopAll = useCallback(() => {
    controllersRef.current.forEach((c) => c.abort());
    controllersRef.current = [];
    setState((prev) => {
      const updated = { ...prev.runs };
      Object.keys(updated).forEach((k) => {
        if (updated[k]?.streaming) {
          updated[k] = { ...updated[k], streaming: false };
        }
      });
      return { ...prev, runs: updated };
    });
  }, [setState]);

  useEffect(() => () => controllersRef.current.forEach((c) => c.abort()), []);

  // The server refuses a Viewer's test call.
  const readOnly = useGatewayReadOnly();
  const executePrompt = useCallback(
    async (promptText, overrideOpts = {}) => {
      const text = String(promptText ?? current.prompt).trim();
      if (!text) return;
      stopAll();
      setLastPrompt(text);

      const playgroundOff = testsUnavailable(delegatedPlaygroundAvailable);
      if (playgroundOff || readOnly) return;
      const useCompare =
        overrideOpts.compareEnabled !== undefined
          ? overrideOpts.compareEnabled
          : current.compareEnabled;
      const useTools =
        overrideOpts.toolsEnabled !== undefined
          ? overrideOpts.toolsEnabled
          : current.toolsEnabled;

      const targets = [
        row.id,
        ...(useCompare && compareModel ? [compareModel.id] : []),
      ];

      const controllers = targets.map(() => new AbortController());
      controllersRef.current = controllers;

      await Promise.all(
        targets.map((targetId, idx) => {
          const targetCaps =
            targetId === row.id
              ? primaryReasoningCaps
              : resolveModelReasoningCapabilities(compareModel || targetId, {
                  supportedParameters: compareModel?.supported_parameters,
                });
          const targetEffort = sanitizeReasoningEffort(
            current.reasoningEffort,
            targetCaps.levels,
          );
          return streamModelResponse({
            gatewayId,
            modelId: targetId,
            prompt: text,
            system: current.system,
            temperature: current.temperature,
            maxTokens: current.maxTokens,
            reasoningEffort: targetEffort,
            toolsEnabled: useTools,
            signal: controllers[idx].signal,
            onUpdate: (runData) => {
              setState((prev) => ({
                ...prev,
                runs: { ...prev.runs, [targetId]: runData },
              }));
            },
          }).catch((err) => {
            if (err?.name === "AbortError" || err?.code === "ERR_CANCELED")
              return;
            setState((prev) => ({
              ...prev,
              runs: {
                ...prev.runs,
                [targetId]: {
                  ...(prev.runs?.[targetId] || {}),
                  streaming: false,
                  error: sanitizeTryErrorMessage(
                    err?.message || err?.detail,
                    "Request failed.",
                  ),
                },
              },
            }));
          });
        }),
      );
    },
    [
      compareModel,
      current.compareEnabled,
      current.maxTokens,
      current.prompt,
      current.reasoningEffort,
      current.system,
      current.temperature,
      current.toolsEnabled,
      primaryReasoningCaps,
      delegatedPlaygroundAvailable,
      gatewayId,
      readOnly,
      row.id,
      setState,
      stopAll,
    ],
  );

  const handleStarterClick = (starter) => {
    patch({ prompt: starter.prompt, toolsEnabled: starter.tools });
    executePrompt(starter.prompt, { toolsEnabled: starter.tools });
  };

  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const temperatureInputRef = useRef(null);
  const resetTemperature = () => {
    patch({ temperature: null });
    temperatureInputRef.current?.focus();
  };
  const temperatureChosen = current.temperature != null;
  const temperatureText = temperatureChosen
    ? current.temperature.toFixed(2)
    : "Default";
  const playgroundDisabled = testsUnavailable(delegatedPlaygroundAvailable);
  const primaryInM = resolveModelRatePerMillion(row, "input");
  const primaryOutM = resolveModelRatePerMillion(row, "output");

  return (
    <Box
      data-testid="model-try-playground"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {playgroundDisabled && (
        <Alert
          severity="info"
          action={
            onOpenApi ? (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={onOpenApi}
              >
                View API
              </Button>
            ) : null
          }
        >
          Delegated playground testing is unavailable on this deployment. Use
          the API tab to call this model directly with your gateway key.
        </Alert>
      )}
      {readOnly && !playgroundDisabled && (
        <Alert severity="info">{GATEWAY_VIEWER_TRY_REASON}</Alert>
      )}
      {/* Top Toolbar: Compare Toggle + Controls + View API */}
      <Box
        sx={{
          p: 1.5,
          borderRadius: 1.5,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1.5,
          // With the labelled Compare with select shown, the switches and
          // buttons line up with its box.
          ...(showCompareSelect && fieldRowSx),
        }}
      >
        <Box
          className={FIELD_ROW_KEEP}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            flexWrap: "wrap",
            ...(showCompareSelect && fieldRowSx),
          }}
        >
          <FormControlLabel
            sx={{ m: 0 }}
            control={
              <Switch
                size="small"
                disabled={compareOptions.length === 0}
                checked={
                  Boolean(current.compareEnabled) && compareOptions.length > 0
                }
                onChange={(e) => patch({ compareEnabled: e.target.checked })}
                inputProps={{ "data-testid": "compare-mode-toggle" }}
              />
            }
            label={<Typography typography="s2">Compare model</Typography>}
          />
          {showCompareSelect && (
            <Box
              sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}
            >
              <input
                type="hidden"
                data-testid="compare-model-select"
                value={compareModel.id}
                readOnly
              />
              <Typography typography="s3" color="text.secondary">
                Compare with
              </Typography>
              <UnifiedModelPicker
                models={compareOptions}
                value={compareModel.id}
                selectedModel={compareModel}
                onChange={(nextId) => patch({ compareModelId: nextId })}
                requireUserApiKey={false}
                showFooter={false}
                placeholder="Select model"
                searchPlaceholder="Search compare models..."
                testId="compare-model-picker"
              />
            </Box>
          )}
          <ThinkingLevelPill
            value={current.reasoningEffort}
            onChange={(nextLevel) => patch({ reasoningEffort: nextLevel })}
            levels={primaryReasoningCaps.levels}
            supportsReasoning={primaryReasoningCaps.supportsReasoning}
            modelName={row.name || row.id}
            disabled={isRunning || readOnly}
            testId="try-thinking-level-pill"
          />
          <FormControlLabel
            sx={{ m: 0 }}
            control={
              <Switch
                size="small"
                checked={Boolean(current.toolsEnabled)}
                onChange={(e) => patch({ toolsEnabled: e.target.checked })}
                inputProps={{ "data-testid": "tools-mode-toggle" }}
              />
            }
            label={<Typography typography="s2">Tool calling</Typography>}
          />
        </Box>

        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Button
            size="small"
            variant="outlined"
            onClick={() => patch({ showControls: !current.showControls })}
            data-testid="toggle-controls-btn"
          >
            {current.showControls ? "Hide controls" : "Controls"}
          </Button>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setApiModalOpen(true)}
            data-testid="view-api-request-btn"
          >
            View API request
          </Button>
        </Box>
      </Box>

      {/* Collapsible Controls Drawer/Panel */}
      <Collapse in={Boolean(current.showControls)}>
        <Box
          data-testid="try-controls-panel"
          sx={{
            p: 2,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "1.4fr 1fr" },
            gap: 2.5,
          }}
        >
          <TextField
            label="System prompt"
            size="small"
            multiline
            minRows={3}
            value={current.system}
            onChange={(e) => patch({ system: e.target.value })}
            fullWidth
          />
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            <Box>
              <Box sx={{ display: "flex", justifyContent: "space-between" }}>
                <Typography
                  typography="s3"
                  color="text.secondary"
                  fontWeight={600}
                >
                  Temperature
                </Typography>
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                  <Fade
                    in={temperatureChosen}
                    timeout={reduceMotion ? 0 : undefined}
                  >
                    <Button
                      size="small"
                      variant="text"
                      color="inherit"
                      aria-label="Reset temperature"
                      onClick={resetTemperature}
                      sx={{
                        my: -1,
                        minWidth: 0,
                        px: 0.75,
                        typography: "s3",
                        zIndex: 1,
                      }}
                    >
                      Reset
                    </Button>
                  </Fade>
                  <Typography typography="s3" sx={{ fontFamily: GATEWAY_MONO }}>
                    {temperatureText}
                  </Typography>
                </Box>
              </Box>
              <Slider
                size="small"
                min={0}
                max={2}
                step={0.05}
                aria-label="Temperature"
                aria-valuetext={temperatureText}
                slotProps={{ input: { ref: temperatureInputRef } }}
                track={temperatureChosen ? "normal" : false}
                value={current.temperature ?? TEMPERATURE_RESTING_POSITION}
                onChange={(_, v) => patch({ temperature: v })}
              />
            </Box>
            <Box>
              <Box sx={{ display: "flex", justifyContent: "space-between" }}>
                <Typography typography="s3" color="text.secondary">
                  Max tokens
                </Typography>
                <Typography typography="s3" sx={{ fontFamily: GATEWAY_MONO }}>
                  {current.maxTokens ?? 1024}
                </Typography>
              </Box>
              <Slider
                size="small"
                min={64}
                max={4096}
                step={64}
                value={Number(current.maxTokens ?? 1024)}
                onChange={(_, v) => patch({ maxTokens: v })}
              />
            </Box>
          </Box>
        </Box>
      </Collapse>

      {/* 1-Click Starter Prompt Pills */}
      <Box
        data-testid="starter-prompt-pills"
        sx={{ display: "flex", flexWrap: "wrap", gap: 1, alignItems: "center" }}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          fontWeight={600}
          sx={{ mr: 0.5 }}
        >
          Quick try:
        </Typography>
        {STARTER_PROMPTS.map((starter) => (
          <Chip
            key={starter.id}
            label={starter.label}
            size="small"
            variant="outlined"
            disabled={isRunning || readOnly}
            onClick={() => handleStarterClick(starter)}
            data-testid={`starter-pill-${starter.id}`}
            sx={{ cursor: "pointer" }}
          />
        ))}
      </Box>

      {/* Prompt Composer */}
      <Box
        component="form"
        onSubmit={(e) => {
          e.preventDefault();
          executePrompt();
        }}
        sx={{
          p: 1.5,
          borderRadius: 1.5,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: 1.25,
        }}
      >
        <TextField
          multiline
          minRows={3}
          maxRows={8}
          size="small"
          label="Prompt"
          placeholder={`Ask ${row.name} anything… (⌘/Ctrl + Enter to stream live)`}
          value={current.prompt}
          onChange={(e) => patch({ prompt: e.target.value })}
          onKeyDown={(e) => {
            if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
              e.preventDefault();
              executePrompt();
            }
          }}
          inputProps={{ "data-testid": "try-prompt-input" }}
          fullWidth
        />
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Typography typography="s3" color="text.secondary">
            {current.toolsEnabled
              ? `Tools attached: ${SAMPLE_WEATHER_TOOL.function.name} · Live Gateway SSE`
              : "Live streaming via Future AGI AI Gateway"}
            {" \u00b7 Streamed answers are never cached"}
          </Typography>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            {(primaryRun || compareRun) && !isRunning && (
              <>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() => patch({ runs: {} })}
                  data-testid="try-clear-btn"
                >
                  Clear
                </Button>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() => executePrompt(lastPrompt || current.prompt)}
                  data-testid="try-regenerate-btn"
                >
                  Regenerate
                </Button>
              </>
            )}
            {/* Two buttons, not one that changes its type: a click on Stop would
                end as a click on Stream live and send the request again. */}
            {isRunning ? (
              <Button
                key="stop"
                type="button"
                size="small"
                variant="outlined"
                color="inherit"
                onClick={stopAll}
                data-testid="try-stop-btn"
              >
                Stop
              </Button>
            ) : (
              <Button
                key="run"
                type="submit"
                size="small"
                variant="contained"
                color="primary"
                disabled={
                  !current.prompt.trim() ||
                  playgroundDisabled ||
                  readOnly ||
                  !gatewayId
                }
                data-testid="try-run-btn"
                sx={{ px: 2.5 }}
              >
                {current.compareEnabled ? "Run both live" : "Stream live"}
              </Button>
            )}
          </Box>
        </Box>
      </Box>

      {/* Live Streaming Output: Single or Side-by-Side Compare */}
      <Box
        sx={{
          display: "grid",
          gap: 2,
          gridTemplateColumns: current.compareEnabled
            ? { xs: "1fr", md: "1fr 1fr" }
            : "1fr",
        }}
      >
        <ResponsePane
          modelId={row.id}
          modelName={row.name}
          vendor={row.vendorName || row.model?.provider}
          run={primaryRun}
          inputPerM={primaryInM}
          outputPerM={primaryOutM}
          testId="try-pane-primary"
        />
        {current.compareEnabled && compareModel && (
          <ResponsePane
            modelId={compareModel.id}
            modelName={compareModel.name}
            vendor={compareModel.vendor}
            run={compareRun}
            inputPerM={compareModel.inputPerM}
            outputPerM={compareModel.outputPerM}
            testId="try-pane-compare"
          />
        )}
      </Box>

      <ViewApiModal
        open={apiModalOpen}
        onClose={() => setApiModalOpen(false)}
        modelId={row.id}
        baseUrl={baseUrl}
        endpoint={endpoint}
        reportedBaseUrl={reportedBaseUrl}
        hosted={hosted}
        deploymentModeConfirmed={deploymentModeConfirmed}
        prompt={current.prompt}
        system={current.system}
        temperature={current.temperature}
        maxTokens={current.maxTokens}
        reasoningEffort={sanitizeReasoningEffort(
          current.reasoningEffort,
          primaryReasoningCaps.levels,
        )}
        onUseRequest={onUseRequest}
      />
    </Box>
  );
}

ModelTryIt.propTypes = {
  row: PropTypes.object.isRequired,
  gatewayId: PropTypes.string,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
  state: PropTypes.object,
  onStateChange: PropTypes.func,
  onOpenApi: PropTypes.func,
  onUseRequest: PropTypes.func,
  delegatedPlaygroundAvailable: PropTypes.bool,
  catalogRows: PropTypes.array,
};
