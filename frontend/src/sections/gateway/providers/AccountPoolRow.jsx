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

import {
  providerBrandAccent,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";

function isOAuthAccount(account) {
  return account?.auth_type === "oauth2" || account?.auth_type === "oauth";
}

function formatTokenStatus(account) {
  if (!isOAuthAccount(account)) return null;
  if (!account.token_expires_at) return "Active · Auto-refresh";
  const diffMs = new Date(account.token_expires_at).getTime() - Date.now();
  if (!Number.isFinite(diffMs)) return "Active · Auto-refresh";
  if (diffMs <= 0) return "Expired · Reconnect";
  const hours = Math.floor(diffMs / 3600000);
  if (hours >= 24) return `Expires in ${Math.floor(hours / 24)}d`;
  if (hours >= 1) return `Expires in ${hours}h`;
  const mins = Math.max(1, Math.floor(diffMs / 60000));
  return `Expires in ${mins}m`;
}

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

function formatCompact(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

function ProviderBadge({ provider }) {
  const theme = useTheme();
  const brand = providerBrandFor(provider);
  const src = providerBrandSrc(brand, theme.palette.mode);
  return (
    <Box
      sx={{
        width: 30,
        height: 30,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: "divider",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        bgcolor: "background.default",
      }}
    >
      {src ? (
        <Box
          component="img"
          src={src}
          alt=""
          sx={{ width: 18, height: 18, objectFit: "contain" }}
        />
      ) : (
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{
            color:
              providerBrandAccent(brand, theme.palette.mode) || "primary.main",
          }}
        >
          {(brand?.initials || String(provider || "AI").slice(0, 2)).toUpperCase()}
        </Typography>
      )}
    </Box>
  );
}

ProviderBadge.propTypes = { provider: PropTypes.string };

function LoadCell({ account }) {
  const theme = useTheme();
  const quota = account.quota || {};
  const headroom = Math.max(0, Math.min(100, Math.round(quota.headroom_pct ?? 100)));
  const utilization = Math.max(
    0,
    Math.min(100, Math.round(quota.utilization_pct ?? 100 - headroom)),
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

  const limitDetail =
    quota.rpm_limit > 0
      ? `${quota.rpm_remaining}/${quota.rpm_limit} RPM`
      : quota.tpm_limit > 0
        ? `${formatCompact(quota.tpm_remaining)}/${formatCompact(quota.tpm_limit)} TPM`
        : account.monthly_usd_cap > 0
          ? `$${(quota.monthly_usd_used ?? 0).toFixed(2)} / $${account.monthly_usd_cap}`
          : account.daily_token_cap > 0
            ? `${formatCompact(quota.daily_tokens_used ?? 0)} / ${formatCompact(account.daily_token_cap)} tok`
            : `${quota.total_requests ?? 0} reqs · Balanced`;

  return (
    <Box sx={{ minWidth: 148 }}>
      <Stack direction="row" justifyContent="space-between" alignItems="center" spacing={1}>
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {cooldownText || `${utilization}% load`}
        </Typography>
        <Chip
          size="small"
          label={
            (account.status || "active").charAt(0).toUpperCase() +
            (account.status || "active").slice(1)
          }
          color={
            account.status === "active"
              ? "success"
              : account.status === "cooling"
                ? "warning"
                : "default"
          }
          variant="outlined"
        />
      </Stack>
      <LinearProgress
        variant="determinate"
        value={cooling ? 100 : Math.max(4, utilization)}
        color={barColor}
        sx={{
          my: 0.5,
          height: 5,
          borderRadius: 3,
          bgcolor: alpha(theme.palette.text.primary, 0.08),
        }}
      />
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
        noWrap
      >
        {limitDetail}
      </Typography>
    </Box>
  );
}

LoadCell.propTypes = { account: PropTypes.object.isRequired };

function CacheCell({ account }) {
  const quota = account.quota || {};
  const hitPct = Math.max(0, Math.min(100, Math.round(quota.cache_hit_rate_pct ?? 0)));
  const cachedTok = quota.cache_read_tokens ?? 0;
  const sticky = quota.sticky_sessions ?? 0;

  return (
    <Box sx={{ minWidth: 120 }}>
      <Typography
        variant="caption"
        fontWeight={600}
        color={hitPct > 0 ? "success.main" : "text.primary"}
        sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
      >
        {hitPct}% hit · {formatCompact(cachedTok)} tok
      </Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
      >
        {sticky} sticky {sticky === 1 ? "session" : "sessions"}
      </Typography>
    </Box>
  );
}

CacheCell.propTypes = { account: PropTypes.object.isRequired };

export default function AccountPoolRow({
  account,
  mobile,
  busy,
  onToggleScope,
  onTogglePause,
  onRemove,
  onTest,
  onViewUsage,
  onRefreshOAuth,
  onReconnect,
}) {
  const isWorkspace = account.scope === "workspace_pool";
  const isOAuth = isOAuthAccount(account);
  const scopeLabel = isWorkspace ? "Team Shared" : "Personal · Only me";
  const authLabel = isOAuth ? "OAuth" : "API Key";
  const tokenStatus = formatTokenStatus(account);
  const ownerDisplay = account.owner_user_id || "workspace";

  const authBadge = (
    <Chip
      size="small"
      label={isOAuth && tokenStatus ? `${authLabel} · ${tokenStatus}` : authLabel}
      color={isOAuth ? "primary" : "default"}
      variant={isOAuth ? "filled" : "outlined"}
      data-testid={`pool-auth-badge-${account.id}`}
    />
  );

  const scopePill = (
    <Tooltip title="Click to switch between Team Shared and Personal">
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

  const usageHref = `${paths.dashboard.gateway.accounts}?tab=usage&account_pool_id=${encodeURIComponent(account.id)}`;

  const actionButtons = (
    <Stack direction="row" spacing={0.75} justifyContent="flex-end" flexWrap="wrap" useFlexGap>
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
      {isOAuth && onRefreshOAuth && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          onClick={() => onRefreshOAuth(account)}
          data-testid={`pool-refresh-oauth-btn-${account.id}`}
        >
          Refresh Token
        </Button>
      )}
      {isOAuth && onReconnect && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          onClick={() => onReconnect(account)}
          data-testid={`pool-reconnect-btn-${account.id}`}
        >
          Reconnect
        </Button>
      )}
      {onTest && (
        <Tooltip title={account.paused ? "Resume this account to test it" : "Send one real request through this account"}>
          <span>
            <Button
              size="small"
              variant="outlined"
              disabled={Boolean(account.paused)}
              onClick={() => onTest(account)}
              data-testid={`pool-test-btn-${account.id}`}
            >
              Test
            </Button>
          </span>
        </Tooltip>
      )}
      <Button
        size="small"
        variant="outlined"
        disabled={busy}
        onClick={() => onTogglePause(account)}
        data-testid={`pool-pause-btn-${account.id}`}
      >
        {account.paused ? "Resume" : "Pause"}
      </Button>
      <Button
        size="small"
        variant="outlined"
        color="error"
        disabled={busy}
        onClick={() => onRemove(account)}
        data-testid={`pool-remove-btn-${account.id}`}
      >
        Remove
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
          <Stack direction="row" spacing={1.25} alignItems="center">
            <ProviderBadge provider={account.provider} />
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Typography variant="subtitle2" fontWeight={600} noWrap>
                {account.label}
              </Typography>
              <Typography variant="caption" color="text.secondary" noWrap>
                {account.provider} · {ownerDisplay} · {account.key_fingerprint}
              </Typography>
            </Box>
          </Stack>
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
            {authBadge}
            {scopePill}
          </Stack>
          <LoadCell account={account} />
          <CacheCell account={account} />
          {actionButtons}
        </Stack>
      </Box>
    );
  }

  return (
    <TableRow hover data-testid={`pool-account-row-${account.id}`}>
      <TableCell>
        <Stack direction="row" spacing={1.25} alignItems="center">
          <ProviderBadge provider={account.provider} />
          <Box sx={{ minWidth: 0 }}>
            <Stack direction="row" spacing={0.75} alignItems="center">
              <Typography variant="body2" fontWeight={600} noWrap>
                {account.label}
              </Typography>
              {authBadge}
            </Stack>
            <Typography variant="caption" color="text.secondary" noWrap>
              {account.provider} · {ownerDisplay} ·{" "}
              <Box component="span" sx={{ fontFamily: "monospace" }}>
                {account.key_fingerprint}
              </Box>
            </Typography>
          </Box>
        </Stack>
      </TableCell>
      <TableCell>{scopePill}</TableCell>
      <TableCell>
        <LoadCell account={account} />
      </TableCell>
      <TableCell>
        <CacheCell account={account} />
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
  onTogglePause: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
  onTest: PropTypes.func,
  onViewUsage: PropTypes.func,
  onRefreshOAuth: PropTypes.func,
  onReconnect: PropTypes.func,
};
