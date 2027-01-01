import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import LinearProgress from "@mui/material/LinearProgress";
import Stack from "@mui/material/Stack";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { GatewayStatusChip } from "../components/frame";
import { extractQuotaWindows, formatAbsoluteReset } from "../utils/resetWindow";
import { accountModelsLine, isFindingModels } from "./accountRefresh";
import { limitResetFacts } from "./limitReset";
import LimitResetLine from "./LimitResetLine";
import { useLiveText } from "../utils/useLiveText";
import QuotaWindowBar from "./QuotaWindowBar";
import {
  accountCapFacts,
  accountCountdowns,
  formatCooldown,
  upstreamRateFacts,
} from "./quotaFacts";

// The stored sign-in is gone or was refused: only a new one helps.
function needsNewSignIn(account) {
  return (
    Boolean(account?.needs_reconnect) || account?.status === "reauth_required"
  );
}

// Only the short-lived access token ran out. The gateway keeps the account in
// use and renews the token with the next request or its half-hourly run.
function isTokenExpired(account) {
  if (account?.status === "expired") return true;
  if (!account?.token_expires_at) return false;
  const diffMs = new Date(account.token_expires_at).getTime() - Date.now();
  return Number.isFinite(diffMs) && diffMs <= 0;
}

const HEALTH_TONE = {
  default: "neutral",
  warning: "warning",
  error: "error",
  success: "healthy",
};

function getLiveHealth(account) {
  if (account?.paused || account?.status === "paused") {
    return {
      label: "Paused",
      color: "default",
      detail: "Account is paused and excluded from routing",
    };
  }
  if (account?.status === "capped") {
    return {
      label: "Capped",
      color: "warning",
      detail: "Daily token or monthly USD cap reached",
    };
  }
  if (account?.status === "cooling") {
    const { cooldown_until: until, cooldown_reason: reason } =
      account.quota || {};
    const resetTime = formatAbsoluteReset(until);
    return {
      label: "Rate-limited",
      color: "warning",
      detail: resetTime
        ? `${formatCooldown(until, reason)} (${resetTime})`
        : "Cooldown",
    };
  }
  if (needsNewSignIn(account)) {
    return {
      label: "Re-auth needed",
      color: "error",
      detail: "The saved sign-in no longer works. Reconnect to resume.",
    };
  }
  if (isTokenExpired(account)) {
    return {
      label: "Token expired",
      color: "warning",
      detail:
        "The gateway renews it with the next request if the provider allows it. Select Refresh to renew it now.",
    };
  }
  // The gateway gives every account a status; a row without one is the saved
  // copy (agentcc/views/account_pools.py, source "persisted").
  if (!account?.status) {
    return {
      label: "Status unknown",
      color: "default",
      detail: "The gateway has not reported this account's status.",
    };
  }
  return {
    label: "Active",
    color: "success",
    detail: "OAuth session healthy and auto-refreshing",
  };
}

const NUM_SX = { display: "block", fontVariantNumeric: "tabular-nums" };

// What limits the account, most binding first: the subscription's rolling
// windows, else the provider's per-minute limits, else the caps set here. The
// caps are listed under the first two as well, since they hold beside them.
function QuotaAndCacheCell({ account }) {
  useLiveText(() => accountCountdowns(account));
  const quota = account.quota || {};
  const hitPct = Math.max(
    0,
    Math.min(100, Math.round(quota.cache_hit_rate_pct ?? 0)),
  );
  const windows = extractQuotaWindows(quota);
  const rates = windows.length ? [] : upstreamRateFacts(quota);
  const caps = accountCapFacts(account);
  const cooldownText =
    account.status === "cooling"
      ? formatCooldown(quota.cooldown_until, quota.cooldown_reason)
      : null;

  const unlimited = !windows.length && !rates.length && !caps.length;
  const headroom = quota.headroom_pct ?? 100;
  const utilization = Math.max(
    0,
    Math.min(100, Math.round(quota.utilization_pct ?? 100 - headroom)),
  );
  let summary = null;
  if (cooldownText) summary = cooldownText;
  else if (unlimited && utilization > 0) summary = `${utilization}% quota used`;
  else if (unlimited)
    summary =
      quota.total_requests > 0 ? "No cap configured" : "Awaiting live usage";

  // With windows each one has its own bar; otherwise one bar shows the
  // tightest limit.
  const usedPct = Math.max(utilization, ...caps.map((cap) => cap.usedPct));
  let barColor = "success";
  if (cooldownText) barColor = "warning";
  else if (usedPct >= 80) barColor = "error";
  else if (usedPct >= 55) barColor = "warning";

  // Only the saved copy of an account comes without a status and a quota.
  if (!account.status && !account.quota) {
    const dailyCap = Number(account.daily_token_cap) || 0;
    const monthlyCap = Number(account.monthly_usd_cap) || 0;
    const capParts = [];
    if (dailyCap > 0) capParts.push(`${dailyCap.toLocaleString()} tokens/day`);
    if (monthlyCap > 0) capParts.push(`$${monthlyCap.toLocaleString()}/month`);
    const capsSummary = capParts.join(" · ");
    return (
      <Stack sx={{ minWidth: 168 }}>
        <Typography variant="s3" color="text.secondary">
          Usage unknown
        </Typography>
        {capsSummary && (
          <Typography variant="s3" color="text.secondary">
            {capsSummary}
          </Typography>
        )}
      </Stack>
    );
  }

  return (
    <Box sx={{ minWidth: 168 }} data-testid={`pool-quota-cell-${account.id}`}>
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        spacing={1}
      >
        <Typography
          variant="s3"
          fontWeight="fontWeightMedium"
          color="text.primary"
          sx={NUM_SX}
        >
          {hitPct}% cache hit
        </Typography>
        {summary && (
          <Tooltip
            title={
              (cooldownText && formatAbsoluteReset(quota.cooldown_until)) || ""
            }
          >
            <Typography variant="s3" color="text.secondary" sx={NUM_SX}>
              {summary}
            </Typography>
          </Tooltip>
        )}
      </Stack>
      {windows.length > 0 ? (
        <Stack spacing={0.5} sx={{ mt: 0.5 }}>
          {windows.map((item) => (
            <QuotaWindowBar
              key={item.id}
              window={item}
              testId={`pool-window-${account.id}-${item.id}`}
            />
          ))}
        </Stack>
      ) : (
        <LinearProgress
          variant="determinate"
          value={cooldownText ? 100 : Math.max(4, usedPct)}
          color={barColor}
          aria-label="Quota used"
          sx={{ mt: 0.5 }}
        />
      )}
      {[...rates, ...caps].map((fact) => (
        <Tooltip key={fact.id} title={formatAbsoluteReset(fact.resetsAt) || ""}>
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ ...NUM_SX, mt: 0.5 }}
          >
            {fact.text}
          </Typography>
        </Tooltip>
      ))}
      <LimitResetLine account={account} testId={`pool-resets-${account.id}`} />
    </Box>
  );
}

QuotaAndCacheCell.propTypes = { account: PropTypes.object.isRequired };

export default function AccountPoolRow({
  account,
  mobile,
  busy,
  refreshFailed = false,
  canMutate = true,
  canToggleScope = true,
  onToggleScope,
  onTogglePause,
  onRemove,
  onViewUsage,
  onTest,
  onEditLimits,
  onRefresh,
  onReconnect,
  onResetLimit,
}) {
  const isWorkspace =
    account.scope === "workspace_pool" || account.scope === "workspace";
  const isPaused = Boolean(account.paused || account.status === "paused");
  const scopeLabel = isWorkspace ? "Team pool" : "Only me";
  const health = getLiveHealth(account);
  // An expired token whose refresh just failed gets the way out as well.
  const needsReauth =
    needsNewSignIn(account) || (refreshFailed && isTokenExpired(account));
  const ownerName = account.owner_name || "";
  const ownerEmail = account.email || account.owner_email || "";
  const secondaryIdentity =
    ownerName ||
    ownerEmail ||
    (isWorkspace ? "Team subscription" : "Personal subscription");
  const renderIdentitySubtitle = () =>
    ownerName && ownerEmail && ownerEmail !== ownerName ? (
      <>
        <span>{ownerName}</span>
        {" · "}
        <span>{ownerEmail}</span>
      </>
    ) : (
      secondaryIdentity
    );

  const scopePill = (
    <Tooltip
      title={
        canToggleScope
          ? "Click to switch between team pool and only me"
          : "Only organization admins can change team pool sharing"
      }
    >
      <Chip
        clickable
        size="small"
        disabled={busy || !canToggleScope}
        aria-disabled={busy || !canToggleScope ? "true" : undefined}
        onClick={() => {
          if (canToggleScope && !busy) {
            onToggleScope(account);
          }
        }}
        data-testid={`pool-scope-toggle-${account.id}`}
        label={scopeLabel}
        variant="outlined"
      />
    </Tooltip>
  );

  const modelsUnverified =
    !isFindingModels(account) &&
    (account?.models_status === "unverified" ||
      account?.models_verified === false);
  const modelsLine = accountModelsLine(account);
  const healthBadge = (
    <Stack
      direction="row"
      spacing={0.5}
      alignItems="center"
      flexWrap="wrap"
      useFlexGap
    >
      <Tooltip title={health.detail}>
        <Box
          component="span"
          sx={{ display: "inline-flex" }}
          data-testid={`pool-health-badge-${account.id}`}
        >
          <GatewayStatusChip
            tone={HEALTH_TONE[health.color] || "neutral"}
            label={health.label}
          />
        </Box>
      </Tooltip>
      {modelsUnverified && (
        <Chip
          size="small"
          variant="outlined"
          label="Models unverified"
          data-testid="models-unverified-chip"
        />
      )}
      {modelsLine && (
        <Tooltip title={modelsLine.detail}>
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ ...NUM_SX, flexBasis: "100%" }}
            data-testid={`pool-models-line-${account.id}`}
          >
            {modelsLine.text}
          </Typography>
        </Tooltip>
      )}
    </Stack>
  );

  const usageHref = `${paths.dashboard.gateway.accounts}?tab=usage&account_pool_id=${encodeURIComponent(account.id)}`;

  // Offered only where somebody could use it, and with the reason when not now.
  const resets = onResetLimit
    ? limitResetFacts(account.quota?.limit_reset)
    : null;
  let resetBlocked = resets?.button === "off" ? resets.reason : "";
  if (resets?.button === "on") {
    if (!canMutate) {
      resetBlocked = "Only someone who manages this account can reset it.";
    } else if (needsReauth) resetBlocked = "Reconnect this account first.";
    else if (isPaused) resetBlocked = "Resume this account first.";
  }

  const secondaryActions = [
    onEditLimits && {
      testId: `pool-limits-btn-${account.id}`,
      label: "Limits",
      onClick: () => onEditLimits(account),
    },
    onTogglePause && {
      testId: `pool-pause-toggle-${account.id}`,
      label: isPaused ? "Resume" : "Pause",
      onClick: () => onTogglePause(account),
    },
    {
      testId: `pool-remove-btn-${account.id}`,
      label: "Disconnect",
      onClick: () => onRemove(account),
    },
  ]
    .filter(Boolean)
    .map((action) => ({ ...action, disabled: busy || !canMutate }));

  const actionButtons = (
    <Stack
      direction="row"
      spacing={0.75}
      justifyContent="flex-end"
      flexWrap="wrap"
      useFlexGap
    >
      <Button
        size="small"
        variant="outlined"
        startIcon={<Iconify icon="solar:chart-2-linear" width={14} />}
        {...(onViewUsage
          ? { onClick: () => onViewUsage(account) }
          : { component: "a", href: usageHref })}
        data-testid={`pool-usage-btn-${account.id}`}
      >
        Usage and logs
      </Button>
      {onTest && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy || isPaused || needsReauth}
          onClick={() => onTest(account)}
          data-testid={`pool-test-btn-${account.id}`}
        >
          Test
        </Button>
      )}
      {(onRefresh || onReconnect) && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy || !canMutate}
          onClick={() =>
            needsReauth && onReconnect
              ? onReconnect(account)
              : onRefresh?.(account)
          }
          data-testid={`pool-refresh-oauth-btn-${account.id}`}
        >
          {needsReauth ? "Reconnect" : "Refresh"}
        </Button>
      )}
      {resets?.button && (
        <Tooltip title={resetBlocked}>
          <span>
            <Button
              size="small"
              variant="outlined"
              disabled={busy || Boolean(resetBlocked)}
              onClick={() => onResetLimit(account)}
              data-testid={`pool-reset-limit-btn-${account.id}`}
            >
              Reset limit
            </Button>
          </span>
        </Tooltip>
      )}
      {secondaryActions.map(({ testId, label, disabled, onClick }) => (
        <Button
          key={testId}
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={onClick}
          data-testid={testId}
        >
          {label}
        </Button>
      ))}
    </Stack>
  );

  if (mobile) {
    return (
      <Box
        data-testid={`pool-account-card-${account.id}`}
        sx={{
          p: 1.5,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack spacing={1.25}>
          <Box sx={{ minWidth: 0 }}>
            <Typography component="div" variant="s1" fontWeight={600} noWrap>
              {account.label || secondaryIdentity || account.provider}
            </Typography>
            {secondaryIdentity && secondaryIdentity !== account.label && (
              <Typography
                component="div"
                variant="s3"
                color="text.secondary"
                noWrap
              >
                {renderIdentitySubtitle()}
              </Typography>
            )}
          </Box>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            flexWrap="wrap"
            useFlexGap
          >
            {scopePill}
            {healthBadge}
          </Stack>
          <QuotaAndCacheCell account={account} />
          {actionButtons}
        </Stack>
      </Box>
    );
  }

  return (
    <TableRow hover data-testid={`pool-account-row-${account.id}`}>
      <TableCell>
        <Box sx={{ minWidth: 0 }}>
          <Typography variant="s1" fontWeight={600} noWrap>
            {account.label || secondaryIdentity || account.provider}
          </Typography>
          {secondaryIdentity && secondaryIdentity !== account.label && (
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{ display: "block" }}
              noWrap
            >
              {renderIdentitySubtitle()}
            </Typography>
          )}
        </Box>
      </TableCell>
      <TableCell>{scopePill}</TableCell>
      <TableCell>{healthBadge}</TableCell>
      <TableCell>
        <QuotaAndCacheCell account={account} />
      </TableCell>
      <TableCell align="right">{actionButtons}</TableCell>
    </TableRow>
  );
}

AccountPoolRow.propTypes = {
  account: PropTypes.object.isRequired,
  mobile: PropTypes.bool,
  busy: PropTypes.bool,
  refreshFailed: PropTypes.bool,
  canMutate: PropTypes.bool,
  canToggleScope: PropTypes.bool,
  onToggleScope: PropTypes.func.isRequired,
  onTogglePause: PropTypes.func,
  onRemove: PropTypes.func.isRequired,
  onViewUsage: PropTypes.func,
  onTest: PropTypes.func,
  onEditLimits: PropTypes.func,
  onRefresh: PropTypes.func,
  onReconnect: PropTypes.func,
  onResetLimit: PropTypes.func,
};
