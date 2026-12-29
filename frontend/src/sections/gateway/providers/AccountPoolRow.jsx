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
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { extractQuotaWindows, formatAbsoluteReset, formatResetCountdown, isLimitedWindowStatus, nextUtcPeriodResetIso } from "../utils/resetWindow";

function formatCooldown(cooldownUntil, cooldownReason) {
  if (!cooldownUntil) return null;
  const labels = { usage_limit_reached: "Usage limit reached", rate_limited_429: "429 rate-limited", http_429: "429 rate-limited", provider_overloaded_529: "Overloaded (529)", http_529: "Overloaded (529)", retryable_error: "Retrying after error" };
  const label = labels[cooldownReason] || "Cooldown";
  return `${label} · ${formatResetCountdown(cooldownUntil) || "Recovering"}`;
}

function isTokenExpired(account) {
  if (account?.status === "reauth_required" || account?.status === "expired") {
    return true;
  }
  if (!account?.token_expires_at) return false;
  const diffMs = new Date(account.token_expires_at).getTime() - Date.now();
  return Number.isFinite(diffMs) && diffMs <= 0;
}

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
      detail: formatCooldown(account?.quota?.cooldown_until, account?.quota?.cooldown_reason) || "429 cooldown",
    };
  }
  if (isTokenExpired(account)) {
    return {
      label: "Re-auth needed",
      color: "error",
      detail: "OAuth token expired — reconnect to resume",
    };
  }
  return {
    label: "Active · Auto-refresh",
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
  const theme = useTheme();
  const quota = account.quota || {};
  const windows = extractQuotaWindows(quota);
  const utilization = Math.max(0, Math.min(100, Math.round(quota.utilization_pct ?? 0)));
  const hitPct = Math.max(0, Math.min(100, Math.round(quota.cache_hit_rate_pct ?? 0)));
  const cooling = account.status === "cooling";
  const cooldownText = cooling ? formatCooldown(quota.cooldown_until, quota.cooldown_reason) : null;
  const hasConfiguredLimit = quota.rpm_limit > 0 || quota.tpm_limit > 0 || Number(account.daily_token_cap || 0) > 0 || Number(account.monthly_usd_cap || 0) > 0;
  const windowText = windows.length ? windows.map((w) => `${w.label}: ${w.usedPct}% · ${formatResetCountdown(w.resetsAt) || "No reset reported"}`).join(" · ") : null;
  const upstreamText = quota.rpm_limit > 0 ? `${quota.rpm_remaining}/${quota.rpm_limit} RPM` : quota.tpm_limit > 0 ? `${formatCompact(quota.tpm_remaining)}/${formatCompact(quota.tpm_limit)} TPM` : null;
  const dailyText = Number(account.daily_token_cap || 0) > 0 ? `${formatCompact(quota.daily_tokens_used || 0)} / ${formatCompact(account.daily_token_cap)} tok/day · ${formatResetCountdown(quota.daily_reset_at || nextUtcPeriodResetIso("daily"))}` : null;
  const monthlyText = Number(account.monthly_usd_cap || 0) > 0 ? `$${Number(quota.monthly_usd_used || 0).toFixed(2)} / $${Number(account.monthly_usd_cap).toLocaleString()}/mo · ${formatResetCountdown(quota.monthly_reset_at || nextUtcPeriodResetIso("monthly"))}` : null;
  const quotaDetail = cooldownText || windowText || upstreamText || dailyText || monthlyText || (quota.total_requests === 0 ? "Awaiting live usage" : hasConfiguredLimit ? `${utilization}% quota used` : "No cap configured");
  const barColor = cooling || windows.some((w) => w.usedPct >= 90 || isLimitedWindowStatus(w.status)) ? "error" : utilization >= 80 ? "error" : utilization >= 55 ? "warning" : "success";
  return <Box sx={{ minWidth: 168 }} data-testid={`pool-quota-cell-${account.id}`}>
    <Stack direction="row" justifyContent="space-between" alignItems="center" spacing={1}>
      <Typography variant="s3" fontWeight={600} color={hitPct > 0 ? "success.main" : "text.primary"} sx={{ fontVariantNumeric: "tabular-nums" }}>{hitPct}% cache hit</Typography>
      <Tooltip title={formatAbsoluteReset(quota.cooldown_until) || ""}><Typography variant="s3" color="text.secondary" sx={{ fontVariantNumeric: "tabular-nums" }}>{quotaDetail}</Typography></Tooltip>
    </Stack>
    {windows.length ? windows.map((w) => <LinearProgress key={w.id} data-testid={`pool-window-${account.id}-${w.id}`} variant="determinate" value={w.usedPct} color={w.usedPct >= 90 || isLimitedWindowStatus(w.status) ? "error" : w.usedPct >= 70 ? "warning" : "success"} sx={{ mt: 0.5, height: 5, borderRadius: 3, bgcolor: alpha(theme.palette.text.primary, 0.08) }} />) : <LinearProgress variant="determinate" value={cooling ? 100 : Math.max(4, utilization)} color={barColor} sx={{ mt: 0.5, height: 5, borderRadius: 3, bgcolor: alpha(theme.palette.text.primary, 0.08) }} />}
  </Box>;
}

QuotaAndCacheCell.propTypes = { account: PropTypes.object.isRequired };

export default function AccountPoolRow({
  account,
  mobile,
  busy,
  onToggleScope,
  onTogglePause,
  onRemove,
  onViewUsage,
  onRefreshOAuth,
  onReconnect,
}) {
  const isWorkspace = account.scope === "workspace_pool";
  const isPaused = Boolean(account.paused || account.status === "paused");
  const scopeLabel = isWorkspace ? "Team Pool" : "Only Me";
  const health = getLiveHealth(account);
  const needsReauth = health.label === "Re-auth needed";
  const secondaryIdentity =
    account.email ||
    account.owner_email ||
    (isWorkspace ? "Team subscription" : "Personal subscription");

  const scopePill = (
    <Tooltip title="Click to switch between Team Pool and Only Me">
      <Chip
        clickable
        size="small"
        disabled={busy}
        onClick={() => onToggleScope(account)}
        data-testid={`pool-scope-toggle-${account.id}`}
        label={scopeLabel}
        color={isWorkspace ? "primary" : "default"}
        variant={isWorkspace ? "filled" : "outlined"}
      />
    </Tooltip>
  );

  const healthBadge = (
    <Tooltip title={health.detail}>
      <Chip
        size="small"
        label={health.label}
        color={health.color}
        variant="outlined"
        data-testid={`pool-health-badge-${account.id}`}
      />
    </Tooltip>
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
        startIcon={<Iconify icon="solar:chart-2-linear" width={15} />}
        {...(onViewUsage
          ? { onClick: () => onViewUsage(account) }
          : { component: "a", href: usageHref })}
        data-testid={`pool-usage-btn-${account.id}`}
      >
        Usage &amp; Logs
      </Button>
      {(onRefreshOAuth || onReconnect) && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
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
      {onTogglePause && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          onClick={() => onTogglePause(account)}
          data-testid={`pool-pause-toggle-${account.id}`}
        >
          {isPaused ? "Resume" : "Pause"}
        </Button>
      )}
      <Button
        size="small"
        variant="outlined"
        disabled={busy}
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
            <Typography variant="s1" fontWeight={600} noWrap>
              {account.label || secondaryIdentity || account.provider}
            </Typography>
            {secondaryIdentity && secondaryIdentity !== account.label && (
              <Typography variant="s3" color="text.secondary" noWrap>
                {secondaryIdentity}
              </Typography>
            )}
          </Box>
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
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
              {secondaryIdentity}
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
  onToggleScope: PropTypes.func.isRequired,
  onTogglePause: PropTypes.func,
  onRemove: PropTypes.func.isRequired,
  onViewUsage: PropTypes.func,
  onRefreshOAuth: PropTypes.func,
  onReconnect: PropTypes.func,
};
