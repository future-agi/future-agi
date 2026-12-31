import React from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  LinearProgress,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import { DetailSection } from "../providers/ui/DetailRows";
import FaIcon from "../providers/ui/FaIcon";
import { formatCost } from "../utils/formatters";
import {
  formatAbsoluteReset,
  formatResetCountdown,
  nextUtcPeriodResetIso,
  windowTone,
} from "../utils/resetWindow";
import { useLiveText } from "../utils/useLiveText";
import { useApiKeyLimits } from "./hooks/useApiKeys";
import { sentenceCase } from "./key-format";

const RATE_LABELS = {
  rpm: "Requests per minute",
  tpm: "Tokens per minute",
  rps: "Requests per second",
  concurrency: "Concurrent requests",
};

function LimitRow({ label, text, usedPct, resetsAt, children, testId }) {
  const countdown = useLiveText(
    () => formatResetCountdown(resetsAt),
    Boolean(resetsAt),
  );
  return (
    <Box data-testid={testId}>
      <Stack
        direction="row"
        justifyContent="space-between"
        flexWrap="wrap"
        useFlexGap
        columnGap={1}
      >
        <Typography typography="s2">{label}</Typography>
        <Tooltip title={formatAbsoluteReset(resetsAt) || ""}>
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {countdown ? `${text} · ${countdown}` : text}
          </Typography>
        </Tooltip>
      </Stack>
      {usedPct !== null && (
        <LinearProgress
          variant="determinate"
          value={usedPct}
          color={windowTone({ usedPct })}
          aria-label={`${label} used`}
          sx={{ mt: 0.5 }}
        />
      )}
      {children}
    </Box>
  );
}

LimitRow.propTypes = {
  label: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
  usedPct: PropTypes.number,
  resetsAt: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  children: PropTypes.node,
  testId: PropTypes.string,
};

const percent = (used, limit) =>
  used === null ? null : Math.max(0, Math.min(100, (used / limit) * 100));

function RateRow({ name, entry }) {
  const used =
    name === "concurrency" ? entry.in_flight ?? entry.used : entry.used;
  const limit = entry.limit.toLocaleString();
  const remaining =
    name === "concurrency" && used !== null
      ? Math.max(0, entry.limit - used)
      : entry.remaining;
  const text =
    used === null
      ? `Limit ${limit}`
      : `${used.toLocaleString()} / ${limit} (${remaining.toLocaleString()} left)`;
  return (
    <LimitRow
      label={RATE_LABELS[name]}
      text={text}
      usedPct={percent(used, entry.limit)}
      resetsAt={entry.resets_at}
      testId={`key-limit-${name}`}
    />
  );
}

RateRow.propTypes = {
  name: PropTypes.string.isRequired,
  entry: PropTypes.object.isRequired,
};

function BudgetRow({ budget }) {
  const limit = formatCost(budget.limit_usd);
  return (
    <LimitRow
      label={`${sentenceCase(budget.scope)} budget${budget.period ? ` (${budget.period})` : ""}`}
      text={
        budget.spent_usd === null
          ? `Limit ${limit}`
          : `${formatCost(budget.spent_usd)} / ${limit}`
      }
      usedPct={percent(budget.spent_usd, budget.limit_usd)}
      resetsAt={budget.resets_at || nextUtcPeriodResetIso(budget.period)}
      testId={`key-budget-${budget.scope}`}
    >
      {budget.in_flight_hold_usd > 0 && (
        <Chip
          size="small"
          variant="outlined"
          label={`+$${budget.in_flight_hold_usd.toFixed(4)} held in flight`}
          sx={{ mt: 0.5 }}
        />
      )}
    </LimitRow>
  );
}

BudgetRow.propTypes = { budget: PropTypes.object.isRequired };

/** What a live key has used of its rate limits and budgets, and the resets. */
export default function KeyLiveLimitsSection({ gatewayId, keyId }) {
  const { data, isLoading, isError, isFetching, refetch } = useApiKeyLimits(
    gatewayId,
    keyId,
  );
  const rates = Object.entries(data?.rate_limits || {}).filter(
    ([, entry]) => entry,
  );
  const budgets = data?.budgets || [];
  let body;
  if (isLoading) {
    body = (
      <Skeleton height={40} role="status" aria-label="Loading live limits…" />
    );
  } else if (isError) {
    body = (
      <Alert severity="warning">
        Live limits for this key could not be loaded.
      </Alert>
    );
  } else if (data?.registered === false) {
    body = (
      <Typography typography="s2" color="text.secondary">
        This key is not registered with the gateway yet, so it has no live
        counters. Sync the keys from the gateway, then refresh.
      </Typography>
    );
  } else if (!data || data.supported === false) {
    body = (
      <Typography typography="s2" color="text.secondary">
        This gateway does not report live counters for a key. The limits set on
        the key are under Settings.
      </Typography>
    );
  } else if (!rates.length && !budgets.length) {
    body = (
      <Typography typography="s2" color="text.secondary">
        No rate limit or budget applies to this key.
      </Typography>
    );
  } else {
    body = (
      <Stack spacing={1.25}>
        {rates.map(([name, entry]) => (
          <RateRow key={name} name={name} entry={entry} />
        ))}
        {budgets.map((budget) => (
          <BudgetRow
            key={`${budget.scope}-${budget.id}-${budget.period}`}
            budget={budget}
          />
        ))}
      </Stack>
    );
  }
  return (
    <Box data-testid="key-live-limits-section">
      <DetailSection
        title="Live limits and resets"
        action={
          <Button
            variant="outlined"
            size="small"
            startIcon={<FaIcon name="reload" />}
            disabled={isFetching}
            onClick={() => refetch()}
            aria-label="Refresh live limits"
          >
            Refresh
          </Button>
        }
      >
        {body}
      </DetailSection>
    </Box>
  );
}

KeyLiveLimitsSection.propTypes = {
  gatewayId: PropTypes.string,
  keyId: PropTypes.string.isRequired,
};
