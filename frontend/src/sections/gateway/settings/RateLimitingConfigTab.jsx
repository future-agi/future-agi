/* eslint-disable react/prop-types */
import React from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Paper,
  Alert,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";

// Whether this gateway applies the org's rate limits: GET /-/config's
// org_sections_enforced (contract K2) lists rate_limiting only when the
// gateway's own rate_limiting switch is on. Absent: unknown.
const EnforcementState = () => {
  const { gatewayId } = useGatewayContext();
  const { data, isLoading } = useGatewayConfig(gatewayId);
  if (isLoading) return null;

  const sections = data?.org_sections_enforced;
  if (!Array.isArray(sections)) {
    return (
      <Alert severity="info" sx={{ mb: 2 }}>
        Enforcement unknown: this gateway does not report which org config
        sections it enforces.
      </Alert>
    );
  }
  if (!sections.includes("rate_limiting")) {
    return (
      <Alert severity="error" sx={{ mb: 2 }}>
        Not enforced on this gateway: its rate limiting is switched off, so
        these limits are stored but no request is checked against them.
      </Alert>
    );
  }
  return (
    <Alert severity="success" sx={{ mb: 2 }}>
      This gateway enforces these limits.
    </Alert>
  );
};

// The routes whose handler applies the org's rate_limiting section; the
// gateway's r7_limits_routes_test.go proves each, and every route the scope
// note names as not counted (r7_limits_speech_test.go the speech relays).
const COUNTED =
  "chat, completions, embeddings, Responses, Messages and Gemini requests";

// The output a token estimate assumes when a request sets no max_tokens
// (tenant.DefaultTPMOutputCap in the gateway).
const DEFAULT_OUTPUT_TOKENS = 4096;

const LimitField = ({ label, field, config, update, help }) => (
  <TextField
    label={label}
    type="number"
    size="small"
    fullWidth
    value={config[field] || ""}
    onChange={(e) => update(field, Number(e.target.value) || 0)}
    inputProps={{ min: 0 }}
    helperText={`${help} 0 = unlimited.`}
  />
);

const RateLimitingConfigTab = ({ rateLimiting, onChange }) => {
  const config = rateLimiting || {};

  const update = (key, value) => {
    onChange({ ...config, [key]: value });
  };

  const field = { config, update };

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2 }}>
        <Icon icon="solar:speedometer-middle-linear" width={24} />
        <Typography variant="h6">Rate limiting</Typography>
      </Stack>

      <EnforcementState />

      <FormControlLabel
        control={
          <Switch
            checked={config.enabled || false}
            onChange={(e) => update("enabled", e.target.checked)}
          />
        }
        label="Enable per-org rate limiting"
        sx={{ mb: 2 }}
      />

      {config.enabled && (
        <Stack spacing={2}>
          <Typography variant="body2" color="text.secondary">
            These limits count chat completions, completions, embeddings
            (/v1/embeddings), Responses, Anthropic Messages and Gemini (/v1beta)
            requests. Each relayed Deepgram or Cartesia speech session counts as
            one request and adds no tokens. A session counts per model only when
            its URL names the model, and a new session is refused while a token
            limit that holds it is spent for the minute. Images, audio
            (/v1/audio), rerank, search, OCR, Assistants, video, realtime and
            scheduled requests are not counted or limited by this section.
          </Typography>

          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle1" fontWeight="600" gutterBottom>
              Organization-Wide Limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="Requests per Minute (RPM)"
                field="global_rpm"
                help={`This organization's ${COUNTED}, from every key, counted together.`}
              />
              <LimitField
                {...field}
                label="Tokens per Minute (TPM)"
                field="global_tpm"
                help={`Tokens (prompt and completion) of this organization's ${COUNTED}, counted together.`}
              />
            </Stack>
          </Paper>

          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle1" fontWeight="600" gutterBottom>
              Per-Key Limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="RPM per Key"
                field="per_key_rpm"
                help={`Each API key's ${COUNTED}, counted separately. A limit set on the key itself is used instead.`}
              />
              <LimitField
                {...field}
                label="TPM per Key"
                field="per_key_tpm"
                help={`Each API key's tokens on ${COUNTED}, counted separately.`}
              />
            </Stack>
          </Paper>

          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle1" fontWeight="600" gutterBottom>
              Per-Model and Per-User Limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="RPM per Model"
                field="per_model_rpm"
                help={`Each model's ${COUNTED} from every key of the organization, counted separately by the model name the request sends.`}
              />
              <LimitField
                {...field}
                label="RPM per User"
                field="per_user_rpm"
                help="Each end user's requests from every key of the organization, counted separately. On every counted route the user is the x-agentcc-user-id or x-agentcc-user header (or metadata.agent.user_id); without one, chat completions, completions, embeddings and Responses use the body's user field. A request that names no user is not limited by this field."
              />
            </Stack>
          </Paper>

          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle1" fontWeight="600" gutterBottom>
              Token estimate
            </Typography>
            <TextField
              label="Output tokens assumed per request"
              type="number"
              size="small"
              fullWidth
              value={config.default_output_tokens || ""}
              onChange={(e) =>
                update("default_output_tokens", Number(e.target.value) || 0)
              }
              inputProps={{ min: 0 }}
              helperText={`A request that sets neither max_completion_tokens nor max_tokens is estimated at its prompt plus the model's maximum output, capped at this many tokens. A lower value lets such requests fit under a small token limit. 0 = ${DEFAULT_OUTPUT_TOKENS}.`}
            />
          </Paper>

          <Typography variant="body2" color="text.secondary">
            Limits count per minute; gateway replicas share the counts when the
            gateway runs with Redis. Before a request runs, its tokens are
            estimated: the prompt plus its max_completion_tokens or max_tokens,
            or, when it sets neither, plus the model&apos;s maximum output
            capped at the output tokens assumed per request (and at most 1024
            for a model the gateway does not know). Embeddings and token-count
            requests are estimated from their input alone. A request is let
            through only when that estimate fits in what is left of this
            minute&apos;s token limit. When it finishes, the estimate is
            replaced by the tokens it used, so a request that uses more than its
            estimate can still take the minute over the limit. A refused request
            gets 429: on chat completions, completions, embeddings and Responses
            it is rate_limit_exceeded naming the field that refused it, with
            Retry-After; on Anthropic Messages and Gemini it is that API&apos;s
            own error, whose message names the field and the seconds to wait. A
            request whose estimate alone is larger than a token limit can never
            fit: it is refused at once, with no Retry-After, and retrying it
            does not help. Set max_tokens on such requests, or lower the output
            tokens assumed per request. An answer served from the response cache
            is not counted against, or refused by, any rate limit.
          </Typography>
        </Stack>
      )}
    </Box>
  );
};

export default RateLimitingConfigTab;
