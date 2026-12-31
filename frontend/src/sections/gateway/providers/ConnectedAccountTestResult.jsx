import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import {
  formatAbsoluteReset,
  formatResetCountdown,
} from "../utils/resetWindow";
import { useLiveText } from "../utils/useLiveText";

const STRATEGY_LABELS = {
  cache_sticky_balanced: "Cache-sticky balanced",
  least_utilized: "Least utilized",
  round_robin: "Round robin",
  priority_fallback: "Priority failover",
  prefix_sticky: "Prefix-sticky",
  oauth_first_api_fallback: "OAuth first, API fallback",
};

function Fact({ label, value, testId }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        typography="s3"
        color="text.secondary"
        sx={{ display: "block" }}
      >
        {label}
      </Typography>
      <Typography
        typography="s1"
        fontWeight="fontWeightMedium"
        data-testid={testId}
        sx={{
          display: "block",
          fontVariantNumeric: "tabular-nums",
          wordBreak: "break-word",
        }}
      >
        {value}
      </Typography>
    </Box>
  );
}
Fact.propTypes = {
  label: PropTypes.string,
  value: PropTypes.node,
  testId: PropTypes.string,
};

/** The outcome of one testConnectedModel run: reply plus routing evidence. */
export default function ConnectedAccountTestResult({ result }) {
  const resetCountdown = useLiveText(
    () => formatResetCountdown(result?.resetsAt),
    Boolean(result?.resetsAt),
  );
  if (!result) return null;
  const routed = result.routedAccount;
  const routedText = routed
    ? `${routed.label || routed.id}${routed.key_fingerprint ? ` · ${routed.key_fingerprint}` : ""}`
    : "—";

  if (result.status !== "ok") {
    const countdown =
      resetCountdown ||
      (result.retryAfterSec > 0 ? `Retry in ${result.retryAfterSec}s` : null);
    const resetTime = formatAbsoluteReset(result.resetsAt);
    return (
      <Stack spacing={1} data-testid="connected-test-error">
        <Alert
          severity={
            result.status === "unavailable" || result.status === "no_account"
              ? "info"
              : "error"
          }
        >
          {result.error}
        </Alert>
        {(result.errorType || countdown) && (
          <Stack direction="row" alignItems="center" spacing={1}>
            {result.errorType && (
              <Chip
                size="small"
                variant="outlined"
                label={result.errorType}
                data-testid="connected-test-error-type"
              />
            )}
            {countdown && (
              <Typography
                typography="s3"
                color="text.secondary"
                data-testid="connected-test-reset"
              >
                {resetTime ? `${countdown} (${resetTime})` : countdown}
              </Typography>
            )}
          </Stack>
        )}
        {routed && (
          <Typography typography="s3" color="text.secondary">
            Tried account: {routedText}
            {result.latencyMs != null ? ` · ${result.latencyMs} ms` : ""}
          </Typography>
        )}
      </Stack>
    );
  }

  const usage = result.usage || {};
  return (
    <Stack spacing={1.25} data-testid="connected-test-result">
      <Box
        data-testid="connected-test-reply"
        sx={{
          m: 0,
          p: 1.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
          typography: "s1",
          fontFamily: "inherit",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          maxHeight: 220,
          overflowY: "auto",
        }}
      >
        {result.reply ||
          (result.finishReason === "length"
            ? "(The model used its whole token budget before replying. Try a shorter prompt or a non-reasoning model.)"
            : "(The model returned an empty reply.)")}
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            sm: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1.25,
        }}
      >
        <Fact
          label="Routed account"
          value={routedText}
          testId="connected-test-routed"
        />
        <Fact
          label="Latency"
          value={`${result.latencyMs ?? "—"} ms`}
          testId="connected-test-latency"
        />
        <Fact
          label="Prompt cache read"
          value={`${result.cacheReadTokens ?? 0} tok${result.stickyHit ? " · sticky hit" : ""}`}
          testId="connected-test-cache"
        />
        <Fact
          label="Tokens in / out"
          value={`${usage.promptTokens ?? 0} / ${usage.completionTokens ?? 0}`}
          testId="connected-test-tokens"
        />
      </Box>
      <Typography typography="s3" color="text.secondary">
        Served by {result.model} ·{" "}
        {STRATEGY_LABELS[result.strategy] || result.strategy} routing
      </Typography>
    </Stack>
  );
}

ConnectedAccountTestResult.propTypes = { result: PropTypes.object };
