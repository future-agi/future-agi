/* eslint-disable react/prop-types */
import React from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Alert,
  Button,
  Collapse,
} from "@mui/material";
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
const COUNTED = "chat, completions, Responses, Messages and Gemini requests";

const NEGATIVE_LIMIT_ERROR = "Must be 0 or greater. 0 = unlimited.";

const NonNegativeLimitInput = ({
  label,
  value,
  onValidChange,
  helperText,
  negativeHelperText = NEGATIVE_LIMIT_ERROR,
}) => {
  const [invalidDraft, setInvalidDraft] = React.useState(null);
  const propNegative = typeof value === "number" && value < 0;
  const hasError = invalidDraft !== null || propNegative;
  const shownValue =
    invalidDraft !== null ? invalidDraft : value || (propNegative ? value : "");

  return (
    <TextField
      label={label}
      type="number"
      size="small"
      fullWidth
      value={shownValue}
      error={hasError}
      onChange={(e) => {
        const raw = e.target.value;
        if (raw === "") {
          setInvalidDraft(null);
          onValidChange(0);
          return;
        }
        const parsed = Number(raw);
        if (!Number.isFinite(parsed) || parsed < 0) {
          setInvalidDraft(raw);
          return;
        }
        setInvalidDraft(null);
        onValidChange(parsed);
      }}
      inputProps={{ min: 0, step: 1 }}
      helperText={hasError ? negativeHelperText : helperText}
    />
  );
};

const LimitField = ({ label, field, config, update, help }) => (
  <NonNegativeLimitInput
    label={label}
    value={config[field]}
    onValidChange={(next) => update(field, next)}
    helperText={`${help} 0 = unlimited.`}
  />
);

const RateLimitingConfigTab = ({ rateLimiting, onChange }) => {
  const config = rateLimiting || {};

  const update = (key, value) => {
    onChange({ ...config, [key]: value });
  };

  const field = { config, update };
  const [showDetails, setShowDetails] = React.useState(false);

  return (
    <Box>
      <Typography typography="m3" component="h3" sx={{ mb: 2 }}>
        Rate limiting
      </Typography>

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
          <Box>
            <Typography typography="s1" color="text.secondary">
              Per-minute request and token limits for this organization. 0 =
              unlimited.
            </Typography>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-expanded={showDetails}
              aria-controls="rate-limit-details"
              onClick={() => setShowDetails((v) => !v)}
              sx={{ mt: 1 }}
            >
              {showDetails ? "Hide counting details" : "How limits are counted"}
            </Button>
          </Box>
          <Collapse in={showDetails} id="rate-limit-details">
            <Stack spacing={1}>
              <Typography typography="s1" color="text.secondary">
                These limits count chat completions, completions, Responses,
                Anthropic Messages and Gemini (/v1beta) requests. Each relayed
                Deepgram or Cartesia speech session counts as one request and
                adds no tokens. A session counts per model only when its URL
                names the model, and a new session is refused while a token
                limit that holds it is spent for the minute. Embeddings
                (/v1/embeddings), images, audio (/v1/audio), rerank, search,
                OCR, Assistants, video, realtime and scheduled requests are not
                counted or limited by this section. Limits set in the
                configuration&apos;s JSON for a team, key, user, model or
                provider also count embeddings, and with a limit of users every
                route reads the user from the header.
              </Typography>
              <Typography typography="s1" color="text.secondary">
                Limits count per minute; gateway replicas share the counts when
                the gateway runs with Redis. A request is let through while this
                minute&apos;s tokens are under the limit, whatever its size, and
                the tokens it used are counted when it finishes. So one request
                can take the minute over the limit, and the next one is refused.
                While a request that the gateway reads as chat runs, its prompt
                and its max_tokens are held against the limits of the
                organization, so requests at the same time can be refused. A
                refused request gets 429: on chat completions, completions and
                Responses it is rate_limit_exceeded naming the field that
                refused it, with Retry-After; on Anthropic Messages and Gemini
                it is that API&apos;s own error, whose message names the field
                and the seconds to wait.
              </Typography>
              <Typography typography="s1" color="text.secondary">
                When output tokens assumed per request is set, a request is let
                through only when its estimate fits in what is left of this
                minute&apos;s token limit. The estimate is the prompt plus its
                max_completion_tokens or max_tokens, or, when it sets neither,
                plus the model&apos;s maximum output capped at that number (and
                at most 1024 for a model the gateway does not know). A request
                whose estimate alone is larger than a token limit can never fit:
                it is refused at once, with no Retry-After, and retrying it does
                not help.
              </Typography>
              <Typography typography="s1" color="text.secondary">
                An answer served from the response cache is not counted against,
                or refused by, any rate limit.
              </Typography>
            </Stack>
          </Collapse>

          <Box component="section">
            <Typography typography="m3" component="h4" sx={{ mb: 1.5 }}>
              Organization-wide limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="Requests per minute (RPM)"
                field="global_rpm"
                help={`This organization's ${COUNTED}, from every key, counted together.`}
              />
              <LimitField
                {...field}
                label="Tokens per minute (TPM)"
                field="global_tpm"
                help={`Tokens (prompt and completion) of this organization's ${COUNTED}, counted together.`}
              />
            </Stack>
          </Box>

          <Box component="section">
            <Typography typography="m3" component="h4" sx={{ mb: 1.5 }}>
              Per-key limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="RPM per key"
                field="per_key_rpm"
                help={`Each API key's ${COUNTED}, counted separately. A limit set on the key itself is used instead.`}
              />
              <LimitField
                {...field}
                label="TPM per key"
                field="per_key_tpm"
                help={`Each API key's tokens on ${COUNTED}, counted separately.`}
              />
            </Stack>
          </Box>

          <Box component="section">
            <Typography typography="m3" component="h4" sx={{ mb: 1.5 }}>
              Per-model and per-user limits
            </Typography>
            <Stack spacing={2}>
              <LimitField
                {...field}
                label="RPM per model"
                field="per_model_rpm"
                help={`Each model's ${COUNTED} from every key of the organization, counted separately by the model name the request sends.`}
              />
              <LimitField
                {...field}
                label="RPM per user"
                field="per_user_rpm"
                help="Each end user's requests from every key of the organization, counted separately. On chat completions the user is x-agentcc-user-id (or metadata.agent.user_id), else the body's user field; on completions and Responses it is the body's user field. Anthropic Messages and Gemini requests, and a request that names no user, are not limited by this field."
              />
            </Stack>
          </Box>

          <Box component="section">
            <Typography typography="m3" component="h4" sx={{ mb: 1.5 }}>
              Token estimate
            </Typography>
            <NonNegativeLimitInput
              label="Output tokens assumed per request"
              value={config.default_output_tokens}
              onValidChange={(next) => update("default_output_tokens", next)}
              negativeHelperText="Must be 0 or greater. Empty or 0 = none."
              helperText="Empty or 0 = none: token limits count what requests used, and refuse none for its size. With a number, a request goes through only when its prompt plus its max_completion_tokens or max_tokens fits in what is left of the minute; one that sets neither counts with the model's maximum output, capped at this number. Coding agents send a large max_tokens: keep the token limits above it."
            />
          </Box>
        </Stack>
      )}
    </Box>
  );
};

export default RateLimitingConfigTab;
