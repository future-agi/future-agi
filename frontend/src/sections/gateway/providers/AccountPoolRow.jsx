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

function formatCooldown(cooldownUntil) {
  if (!cooldownUntil) return null;
  const remainingSec = Math.max(
    0,
    Math.ceil((new Date(cooldownUntil).getTime() - Date.now()) / 1000),
  );
  if (remainingSec <= 0) return "Recovering";
  if (remainingSec < 60) return `429 cooldown · ${remainingSec}s`;
  const mins = Math.floor(remainingSec / 60);
  const secs = remainingSec % 60;
  return `429 cooldown · ${mins}m ${secs}s`;
}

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
    return {
      label: "Rate-limited",
      color: "warning",
      detail: formatCooldown(account?.quota?.cooldown_until) || "429 cooldown",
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

function formatCompact(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

function QuotaAndCacheCell({ account }) {
  const quota = account.quota || {};
  const headroom = Math.max(
    0,
    Math.min(100, Math.round(quota.headroom_pct ?? 100)),
  );
  const utilization = Math.max(
    0,
    Math.min(100, Math.round(quota.utilization_pct ?? 100 - headroom)),
  );
  const hitPct = Math.max(
    0,
    Math.min(100, Math.round(quota.cache_hit_rate_pct ?? 0)),
  );
  const cooling = account.status === "cooling";
  const cooldownText = cooling ? formatCooldown(quota.cooldown_until) : null;
  const barColor = cooling
    ? "warning"
    : utilization >= 80
      ? "error"
      : utilization >= 55
        ? "warning"
        : "success";

  const hasConfiguredLimit =
    quota.rpm_limit > 0 ||
    quota.tpm_limit > 0 ||
    Number(account.daily_token_cap || 0) > 0 ||
    Number(account.monthly_usd_cap || 0) > 0;

  const quotaDetail =
    cooldownText ||
    (quota.rpm_limit > 0
      ? `${quota.rpm_remaining}/${quota.rpm_limit} RPM`
      : quota.tpm_limit > 0
        ? `${formatCompact(quota.tpm_remaining)}/${formatCompact(quota.tpm_limit)} TPM`
        : !hasConfiguredLimit && utilization === 0
          ? "No limit set"
          : `${utilization}% quota used`);

  const capParts = [];
  if (Number(account.daily_token_cap) > 0) {
    capParts.push(
      `${Number(account.daily_token_cap).toLocaleString()} tokens/day`,
    );
  }
  if (Number(account.monthly_usd_cap) > 0) {
    capParts.push(`$${Number(account.monthly_usd_cap).toLocaleString()}/month`);
  }
  const capsSummary = capParts.join(" · ");

  // Only the saved copy of an account comes without a status and a quota.
  if (!account.status && !account.quota) {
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
    <Box sx={{ minWidth: 168 }}>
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
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {hitPct}% cache hit
        </Typography>
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {quotaDetail}
        </Typography>
      </Stack>
      <LinearProgress
        variant="determinate"
        value={cooling ? 100 : Math.max(4, utilization)}
        color={barColor}
        sx={{ mt: 0.5 }}
      />
      {capsSummary && (
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ display: "block", mt: 0.5, fontVariantNumeric: "tabular-nums" }}
        >
          {capsSummary}
        </Typography>
      )}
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
  onRefreshOAuth,
  onReconnect,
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
    account?.models_status === "unverified" ||
    account?.models_verified === false;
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
    </Stack>
  );

  const usageHref = `${paths.dashboard.gateway.accounts}?tab=usage&account_pool_id=${encodeURIComponent(account.id)}`;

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
      {(onRefreshOAuth || onReconnect) && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy || !canMutate}
          onClick={() =>
            needsReauth && onReconnect
              ? onReconnect(account)
              : onRefreshOAuth?.(account)
          }
          data-testid={`pool-refresh-oauth-btn-${account.id}`}
        >
          {needsReauth ? "Reconnect" : "Refresh"}
        </Button>
      )}
      {onEditLimits && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy || !canMutate}
          onClick={() => onEditLimits(account)}
          data-testid={`pool-limits-btn-${account.id}`}
        >
          Limits
        </Button>
      )}
      {onTogglePause && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy || !canMutate}
          onClick={() => onTogglePause(account)}
          data-testid={`pool-pause-toggle-${account.id}`}
        >
          {isPaused ? "Resume" : "Pause"}
        </Button>
      )}
      <Button
        size="small"
        variant="outlined"
        disabled={busy || !canMutate}
        onClick={() => onRemove(account)}
        data-testid={`pool-remove-btn-${account.id}`}
      >
        Disconnect
      </Button>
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
  onRefreshOAuth: PropTypes.func,
  onReconnect: PropTypes.func,
};
