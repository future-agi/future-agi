/* eslint-disable react-refresh/only-export-components */
import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert, Box, Button, Chip, DialogActions, DialogContent, DialogTitle,
  FormControlLabel, MenuItem, Stack, Switch, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, TextField, Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import useAccountPools from "./hooks/useAccountPools";
import useAccountPoolPolicy from "./hooks/useAccountPoolPolicy";

const OAUTH_PROVIDERS = [
  { id: "openai-codex", label: "OpenAI Codex (OAuth)" },
  { id: "gemini", label: "Google Gemini (OAuth)" },
];

export const BALANCING_STRATEGY_OPTIONS = [
  { value: "cache_sticky_balanced", label: "Cache-Sticky Balanced" },
  { value: "least_utilized", label: "Least Utilized" },
  { value: "priority_fallback", label: "Priority Fallback" },
  { value: "round_robin", label: "Round Robin" },
  { value: "prefix_sticky", label: "Prefix-Sticky" },
  { value: "oauth_first_api_fallback", label: "OAuth First, API Fallback" },
];

const errorInfo = (err, fallback) => ({
  code: err?.error?.code || "",
  message: err?.error?.message || err?.message || fallback,
});

const normalizeScopeValue = (scope) =>
  scope === "workspace" || scope === "workspace_pool" ? "workspace_pool" : "personal";

const formatLimits = (acc) => {
  const parts = [];
  const quota = acc?.quota || {};
  if (Number(acc.daily_token_cap) > 0) {
    const used = Number(quota.daily_tokens_used);
    if (Number.isFinite(used) && quota.daily_tokens_used !== undefined) {
      parts.push(`${used.toLocaleString()} / ${Number(acc.daily_token_cap).toLocaleString()} tokens/day`);
    } else {
      parts.push(`${Number(acc.daily_token_cap).toLocaleString()} tokens/day`);
    }
  }
  if (Number(acc.monthly_usd_cap) > 0) {
    const used = Number(quota.monthly_usd_used);
    if (Number.isFinite(used) && quota.monthly_usd_used !== undefined) {
      parts.push(`$${used.toFixed(2)} / $${Number(acc.monthly_usd_cap).toLocaleString()}/month`);
    } else {
      parts.push(`$${Number(acc.monthly_usd_cap).toLocaleString()}/month`);
    }
  }
  return parts.length ? parts.join(" · ") : "No limits";
};

// Owners and accounts are shown by human-readable label/name/email, never by raw ids.
const ownerLabel = (acc) => acc.owner_name || acc.owner_email || "";
const accountDisplayLabel = (acc) => acc?.label || acc?.name || "Connected account";

export default function AccountPoolsPanel({ onInspectLogs }) {
  const {
    accounts, loading, error, startOAuth, togglePaused, updateAccount,
    saveOAuthClient, refreshOAuth, removeAccount,
  } = useAccountPools();
  const { policy, setCodexSharing, setStrategy } = useAccountPoolPolicy();
  const savedStrategy =
    typeof policy?.strategy === "string" && policy.strategy.trim()
      ? policy.strategy.trim()
      : "cache_sticky_balanced";
  const strategyOptions = BALANCING_STRATEGY_OPTIONS.some(
    (opt) => opt.value === savedStrategy,
  )
    ? BALANCING_STRATEGY_OPTIONS
    : [
        ...BALANCING_STRATEGY_OPTIONS,
        { value: savedStrategy, label: savedStrategy },
      ];
  const [showConnect, setShowConnect] = useState(false);
  const [provider, setProvider] = useState("openai-codex");
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState("personal");
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState("");
  const [needsClient, setNeedsClient] = useState(false);
  const [clientForm, setClientForm] = useState({ client_id: "", client_secret: "" });
  const [limitsFor, setLimitsFor] = useState(null);
  const [limits, setLimits] = useState({ daily_token_cap: "", monthly_usd_cap: "" });
  const [ownerNoticeDismissed, setOwnerNoticeDismissed] = useState(() => {
    try {
      return (
        typeof window !== "undefined" &&
        window.localStorage?.getItem("agentcc_oauth_only_notice_dismissed") ===
          "true"
      );
    } catch {
      return false;
    }
  });

  const dismissOwnerNotice = () => {
    setOwnerNoticeDismissed(true);
    try {
      window.localStorage?.setItem(
        "agentcc_oauth_only_notice_dismissed",
        "true",
      );
    } catch {
      // ignore storage errors in restricted contexts
    }
  };

  const insecureOrigin = typeof window !== "undefined" && window.location.protocol !== "https:";
  const httpBlocked = insecureOrigin && provider !== "openai-codex";

  const run = async (fn, fallback) => {
    setActionError("");
    try {
      await fn();
    } catch (err) {
      setActionError(errorInfo(err, fallback).message);
    }
  };

  const connect = async (targetProvider, targetLabel, targetScope) => {
    setSubmitting(true);
    setActionError("");
    setNeedsClient(false);
    try {
      const res = await startOAuth({
        provider: targetProvider,
        label: targetLabel.trim() || targetProvider,
        scope: targetScope,
      });
      const url = res?.authorize_url || res?.authorization_url;
      if (url) window.location.assign(url);
      setShowConnect(false);
      setLabel("");
    } catch (err) {
      const { code, message } = errorInfo(err, "Failed to start OAuth connection.");
      setNeedsClient(code === "oauth_client_not_configured");
      setActionError(message);
    } finally {
      setSubmitting(false);
    }
  };

  const handleSaveClient = () =>
    run(async () => {
      await saveOAuthClient({ provider, ...clientForm });
      setNeedsClient(false);
      setClientForm({ client_id: "", client_secret: "" });
      await connect(provider, label, scope);
    }, "Failed to save the OAuth client.");

  const openLimits = (acc) => {
    setLimitsFor(acc);
    setLimits({
      daily_token_cap: acc.daily_token_cap ? String(acc.daily_token_cap) : "",
      monthly_usd_cap: acc.monthly_usd_cap ? String(acc.monthly_usd_cap) : "",
    });
  };

  const saveLimits = () =>
    run(async () => {
      await updateAccount(limitsFor.id, {
        daily_token_cap: Number(limits.daily_token_cap) || 0,
        monthly_usd_cap: Number(limits.monthly_usd_cap) || 0,
      });
      setLimitsFor(null);
    }, "Failed to save limits.");

  return (
    <Stack spacing={2}>
      <Stack direction="row" justifyContent="space-between" alignItems="center">
        <Box>
          <Typography variant="subtitle1">OAuth Connected Accounts</Typography>
          <Typography variant="body2" color="text.secondary">
            Connect provider subscriptions via OAuth (including OpenAI Codex OAuth). Configure raw API keys under Gateway Providers.
          </Typography>
        </Box>
        <Button variant="contained" onClick={() => setShowConnect((v) => !v)}>
          {showConnect ? "Close" : "Connect OAuth Account"}
        </Button>
      </Stack>

      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={2}
        alignItems={{ xs: "flex-start", sm: "center" }}
      >
        <TextField
          select
          size="small"
          label="Balancing"
          value={savedStrategy}
          onChange={(e) =>
            run(
              () => setStrategy(e.target.value),
              "Failed to update the balancing policy.",
            )
          }
          inputProps={{ "data-testid": "account-pool-balancing-select" }}
          sx={{ minWidth: 260 }}
        >
          {strategyOptions.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
        </TextField>

        <FormControlLabel
          control={
            <Switch
              checked={policy.allow_shared_codex_subscriptions === true}
              onChange={(e) =>
                run(
                  () => setCodexSharing(e.target.checked),
                  "Failed to update the sharing policy.",
                )
              }
            />
          }
          label="Allow sharing one personal Codex (ChatGPT) subscription with the whole workspace"
        />
      </Stack>

      {showConnect && (
        <Box sx={{ p: 2, border: 1, borderColor: "divider", borderRadius: 1 }}>
          <Stack spacing={2}>
            <Typography variant="subtitle2">Connect OAuth Account</Typography>
            {httpBlocked && (
              <Alert severity="info">
                Browser sign-in for this provider needs this app to be served over HTTPS on a public hostname.
                Open the dashboard through its HTTPS URL, or use OpenAI Codex.
              </Alert>
            )}
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
              <TextField select size="small" label="OAuth Provider" value={provider} onChange={(e) => setProvider(e.target.value)} fullWidth>
                {OAUTH_PROVIDERS.map((p) => <MenuItem key={p.id} value={p.id}>{p.label}</MenuItem>)}
              </TextField>
              <TextField size="small" label="Label" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. Team Codex Subscription" fullWidth />
              <TextField select size="small" label="Scope" value={scope} onChange={(e) => setScope(e.target.value)} fullWidth>
                <MenuItem value="personal">Personal</MenuItem>
                <MenuItem value="workspace_pool">Workspace</MenuItem>
              </TextField>
            </Stack>
            {needsClient && (
              <Stack spacing={1}>
                <Typography variant="body2">
                  Add the OAuth client app for this provider to continue.
                </Typography>
                <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                  <TextField size="small" label="Client ID" value={clientForm.client_id} onChange={(e) => setClientForm((f) => ({ ...f, client_id: e.target.value }))} fullWidth />
                  <TextField size="small" type="password" label="Client secret" value={clientForm.client_secret} onChange={(e) => setClientForm((f) => ({ ...f, client_secret: e.target.value }))} fullWidth />
                  <Button size="small" variant="outlined" onClick={handleSaveClient} disabled={!clientForm.client_id.trim()}>
                    Save client
                  </Button>
                </Stack>
              </Stack>
            )}
            <Stack direction="row" spacing={1} justifyContent="flex-end">
              <Button size="small" onClick={() => setShowConnect(false)}>Cancel</Button>
              <Button size="small" variant="contained" onClick={() => connect(provider, label, scope)} disabled={submitting || httpBlocked}>Continue with OAuth</Button>
            </Stack>
          </Stack>
        </Box>
      )}

      {!ownerNoticeDismissed && (
        <Alert
          severity="info"
          onClose={dismissOwnerNotice}
          data-testid="oauth-only-owner-notice"
        >
          Connected Accounts is OAuth-only. Any legacy API-key connections must
          be configured under Gateway Providers (BYOK).
        </Alert>
      )}

      {error && <Alert severity="error">{error}</Alert>}
      {actionError && <Alert severity="error">{actionError}</Alert>}

      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Account</TableCell>
              <TableCell>Provider</TableCell>
              <TableCell>Scope</TableCell>
              <TableCell>Limits</TableCell>
              <TableCell>Status</TableCell>
              <TableCell align="right">Actions</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {!loading && accounts.length === 0 ? (
              <TableRow>
                <TableCell colSpan={6}>
                  <Typography variant="body2" color="text.secondary">No OAuth accounts connected yet.</Typography>
                </TableCell>
              </TableRow>
            ) : (
              accounts.map((acc) => (
                <TableRow key={acc.id}>
                  <TableCell>
                    <Typography variant="body2">{accountDisplayLabel(acc)}</Typography>
                    {ownerLabel(acc) && (
                      <Typography variant="caption" color="text.secondary">{ownerLabel(acc)}</Typography>
                    )}
                  </TableCell>
                  <TableCell>{acc.provider}</TableCell>
                  <TableCell>
                    <TextField
                      select
                      size="small"
                      value={normalizeScopeValue(acc.scope)}
                      onChange={(e) => run(() => updateAccount(acc.id, { scope: e.target.value }), "Failed to change scope.")}
                      inputProps={{ "aria-label": `Scope for ${accountDisplayLabel(acc)}` }}
                    >
                      <MenuItem value="personal">Personal</MenuItem>
                      <MenuItem value="workspace_pool">Workspace</MenuItem>
                    </TextField>
                  </TableCell>
                  <TableCell>
                    <Typography variant="caption">{formatLimits(acc)}</Typography>
                  </TableCell>
                  <TableCell>
                    <Stack direction="row" spacing={0.5} alignItems="center" flexWrap="wrap">
                      {acc.needs_reconnect || acc.reauth_required || acc.status === "reauth_required" ? (
                        <Chip size="small" color="error" label="Reconnect needed" />
                      ) : (
                        <Chip size="small" color={acc.paused ? "warning" : "success"} label={acc.paused ? "Paused" : "Active"} />
                      )}
                      {(acc.models_status === "unverified" ||
                        acc.models_verified === false) && (
                        <Chip
                          size="small"
                          variant="outlined"
                          label="Models unverified"
                          data-testid="models-unverified-chip"
                        />
                      )}
                    </Stack>
                  </TableCell>
                  <TableCell align="right">
                    <Stack direction="row" spacing={1} justifyContent="flex-end">
                      {onInspectLogs && <Button size="small" onClick={() => onInspectLogs(acc.id)}>Logs</Button>}
                      {acc.needs_reconnect || acc.reauth_required || acc.status === "reauth_required" ? (
                        <Button size="small" onClick={() => connect(acc.provider, acc.label || "", acc.scope || "personal")}>Reconnect</Button>
                      ) : (
                        <Button size="small" onClick={() => run(() => refreshOAuth(acc.id), "Failed to refresh the account.")}>Refresh</Button>
                      )}
                      <Button size="small" onClick={() => openLimits(acc)}>Limits</Button>
                      <Button size="small" onClick={() => run(() => togglePaused(acc.id, !acc.paused), "Failed to update the account.")}>{acc.paused ? "Resume" : "Pause"}</Button>
                      <Button size="small" color="error" onClick={() => run(() => removeAccount(acc.id), "Failed to disconnect the account.")}>Disconnect</Button>
                    </Stack>
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <ClosableDialog open={Boolean(limitsFor)} onClose={() => setLimitsFor(null)} fullWidth maxWidth="xs">
        <DialogTitle>Limits for {accountDisplayLabel(limitsFor)}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 1 }}>
            <TextField size="small" type="number" label="Daily token limit" helperText="0 or empty means no limit" value={limits.daily_token_cap} onChange={(e) => setLimits((l) => ({ ...l, daily_token_cap: e.target.value }))} />
            <TextField size="small" type="number" label="Monthly USD limit" helperText="0 or empty means no limit" value={limits.monthly_usd_cap} onChange={(e) => setLimits((l) => ({ ...l, monthly_usd_cap: e.target.value }))} />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setLimitsFor(null)}>Cancel</Button>
          <Button variant="contained" onClick={saveLimits}>Save limits</Button>
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
}

AccountPoolsPanel.propTypes = {
  onInspectLogs: PropTypes.func,
};
