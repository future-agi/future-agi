import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Link,
  MenuItem,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import useAccountPools from "./hooks/useAccountPools";
import {
  extractPoolError,
  hasSavedOAuthClient,
  isBrowserOAuthCallbackSupported,
  normalizeOAuthProviderId,
  parseOAuthCallbackInput,
} from "./accountPoolOAuthUtils";
import useAccountPoolPolicy from "./hooks/useAccountPoolPolicy";

const PENDING_OAUTH_STORAGE_KEY = "agentcc_pending_oauth_flow";

// Anthropic/Claude subscription OAuth stays excluded here per the Gateway Connected Accounts policy
// (Anthropic uses API keys under Gateway Providers).
const OAUTH_PROVIDERS = [
  {
    id: "openai-codex",
    label: "OpenAI Codex (OAuth)",
    requiresClientConfig: false,
    manualCallback: true,
  },
  {
    id: "openrouter-oauth",
    label: "OpenRouter (OAuth PKCE)",
    requiresClientConfig: false,
    manualCallback: false,
  },
  {
    id: "google-oauth",
    label: "Google Gemini (OAuth)",
    requiresClientConfig: true,
    manualCallback: false,
  },
  {
    id: "github-models",
    label: "GitHub Models / Copilot (OAuth)",
    requiresClientConfig: true,
    manualCallback: false,
  },
  {
    id: "xai-oauth",
    label: "xAI Grok (OAuth)",
    requiresClientConfig: true,
    manualCallback: false,
  },
  {
    id: "kimi-oauth",
    label: "Kimi / Moonshot (OAuth)",
    requiresClientConfig: true,
    manualCallback: false,
  },
];

const providerMetaById = (providerId) => {
  const normalized = normalizeOAuthProviderId(providerId);
  return (
    OAUTH_PROVIDERS.find(
      (p) => normalizeOAuthProviderId(p.id) === normalized,
    ) || {
      id: providerId,
      label: providerId || "this provider",
      requiresClientConfig: true,
      manualCallback: false,
    }
  );
};

const errorCodeOf = (err) =>
  String(
    err?.error?.code || err?.response?.data?.error?.code || "",
  ).toLowerCase();

const normalizeScopeValue = (scope) =>
  scope === "workspace" || scope === "workspace_pool"
    ? "workspace_pool"
    : "personal";

const formatLimits = (acc) => {
  const parts = [];
  const quota = acc?.quota || {};
  if (Number(acc.daily_token_cap) > 0) {
    const used = Number(quota.daily_tokens_used);
    if (Number.isFinite(used) && quota.daily_tokens_used !== undefined) {
      parts.push(
        `${used.toLocaleString()} / ${Number(acc.daily_token_cap).toLocaleString()} tokens/day`,
      );
    } else {
      parts.push(`${Number(acc.daily_token_cap).toLocaleString()} tokens/day`);
    }
  }
  if (Number(acc.monthly_usd_cap) > 0) {
    const used = Number(quota.monthly_usd_used);
    if (Number.isFinite(used) && quota.monthly_usd_used !== undefined) {
      parts.push(
        `$${used.toFixed(2)} / $${Number(acc.monthly_usd_cap).toLocaleString()}/month`,
      );
    } else {
      parts.push(`$${Number(acc.monthly_usd_cap).toLocaleString()}/month`);
    }
  }
  return parts.length ? parts.join(" · ") : "No limits";
};

// Owners and accounts are shown by human-readable label/name/email, never by raw ids.
const ownerLabel = (acc) => acc.owner_name || acc.owner_email || "";
const accountDisplayLabel = (acc) =>
  acc?.label || acc?.name || "Connected account";

const readPendingOAuthFlow = () => {
  try {
    if (typeof window === "undefined") return null;
    const raw = window.sessionStorage?.getItem(PENDING_OAUTH_STORAGE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
};

const writePendingOAuthFlow = (flow) => {
  try {
    if (typeof window === "undefined") return;
    if (!flow) {
      window.sessionStorage?.removeItem(PENDING_OAUTH_STORAGE_KEY);
    } else {
      window.sessionStorage?.setItem(
        PENDING_OAUTH_STORAGE_KEY,
        JSON.stringify(flow),
      );
    }
  } catch {
    // ignore storage errors in restricted contexts
  }
};

const clearOAuthQueryParams = () => {
  try {
    if (typeof window === "undefined") return;
    const url = new URL(window.location.href);
    ["code", "state", "error", "error_description"].forEach((k) =>
      url.searchParams.delete(k),
    );
    const cleaned = `${url.pathname}${url.search}${url.hash}`;
    window.history?.replaceState({}, "", cleaned);
  } catch {
    // ignore history errors in test/restricted environments
  }
};

export default function AccountPoolsPanel({ onInspectLogs }) {
  const {
    accounts,
    oauthClientConfigs,
    loading,
    error,
    startOAuth,
    exchangeOAuth,
    togglePaused,
    updateAccount,
    saveOAuthClient,
    refreshOAuth,
    removeAccount,
  } = useAccountPools();
  const { policy, setCodexSharing } = useAccountPoolPolicy();
  const [showConnect, setShowConnect] = useState(false);
  const [provider, setProvider] = useState("openai-codex");
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState("personal");
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState("");
  const [actionSuccess, setActionSuccess] = useState("");
  const [needsClient, setNeedsClient] = useState(false);
  const [clientForm, setClientForm] = useState({
    client_id: "",
    client_secret: "",
  });
  const [manualFlow, setManualFlow] = useState(null);
  const [manualCallbackInput, setManualCallbackInput] = useState("");
  const [limitsFor, setLimitsFor] = useState(null);
  const [limits, setLimits] = useState({
    daily_token_cap: "",
    monthly_usd_cap: "",
  });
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
  const callbackHandledRef = useRef(false);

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

  const callbackUri =
    typeof window !== "undefined"
      ? `${window.location.origin}/dashboard/gateway/accounts`
      : "";
  const callbackSupported =
    typeof window === "undefined"
      ? true
      : isBrowserOAuthCallbackSupported(callbackUri);
  const selectedProviderMeta = providerMetaById(provider);
  const isCodexSelected =
    normalizeOAuthProviderId(provider) === "openai-codex";
  const httpBlocked = !callbackSupported && !isCodexSelected;
  const hasClientForSelected = hasSavedOAuthClient(
    oauthClientConfigs,
    provider,
  );
  const missingClientConfig =
    selectedProviderMeta.requiresClientConfig && !hasClientForSelected;
  const showClientForm = needsClient || missingClientConfig;

  // Complete browser OAuth redirects landing back on /dashboard/gateway/accounts?code=...&state=...
  useEffect(() => {
    if (callbackHandledRef.current || typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search || "");
    const oauthError =
      params.get("error_description") || params.get("error") || "";
    const code = (params.get("code") || "").trim();
    const urlState = (params.get("state") || "").trim();
    if (!oauthError && !code) return;

    callbackHandledRef.current = true;
    const pending = readPendingOAuthFlow();
    clearOAuthQueryParams();

    if (oauthError) {
      writePendingOAuthFlow(null);
      setActionError(
        extractPoolError(
          { message: oauthError },
          "OAuth authorization was cancelled or declined.",
        ),
      );
      return;
    }

    const effectiveState = urlState || String(pending?.state || "").trim();
    if (!effectiveState) {
      writePendingOAuthFlow(null);
      setActionError(
        "OAuth callback was missing its verification state. Please start Connect OAuth Account again.",
      );
      return;
    }

    setSubmitting(true);
    setActionError("");
    setActionSuccess("");
    exchangeOAuth({
      code,
      state: effectiveState,
      provider: pending?.provider,
      label: pending?.label,
      scope: pending?.scope || "personal",
      redirectUri: pending?.redirect_uri || callbackUri,
    })
      .then(() => {
        writePendingOAuthFlow(null);
        const provLabel = pending?.provider
          ? providerMetaById(pending.provider).label
          : "OAuth";
        setActionSuccess(`${provLabel} account connected successfully.`);
      })
      .catch((err) => {
        writePendingOAuthFlow(null);
        setActionError(
          extractPoolError(err, "Failed to complete OAuth sign-in."),
        );
      })
      .finally(() => {
        setSubmitting(false);
      });
  }, [callbackUri, exchangeOAuth]);

  const run = async (fn, fallback) => {
    setActionError("");
    setActionSuccess("");
    try {
      await fn();
    } catch (err) {
      setActionError(extractPoolError(err, fallback));
    }
  };

  const connect = async (
    targetProvider,
    targetLabel,
    targetScope,
    { skipClientPrecheck = false } = {},
  ) => {
    const meta = providerMetaById(targetProvider);
    const targetIsCodex =
      normalizeOAuthProviderId(targetProvider) === "openai-codex";
    if (!callbackSupported && !targetIsCodex) {
      setShowConnect(true);
      setProvider(meta.id);
      setActionError(
        "Browser OAuth sign-in requires HTTPS on a public hostname (or localhost). Open the dashboard over HTTPS, or use OpenAI Codex manual sign-in.",
      );
      return;
    }
    if (
      !skipClientPrecheck &&
      meta.requiresClientConfig &&
      !hasSavedOAuthClient(oauthClientConfigs, targetProvider)
    ) {
      setShowConnect(true);
      setProvider(meta.id);
      setNeedsClient(true);
      return;
    }

    setSubmitting(true);
    setActionError("");
    setActionSuccess("");
    setNeedsClient(false);
    setManualFlow(null);
    setManualCallbackInput("");
    try {
      const effectiveLabel = targetLabel.trim() || meta.label;
      const res = await startOAuth({
        provider: targetProvider,
        label: effectiveLabel,
        scope: targetScope,
        ...(targetIsCodex ? {} : { redirectUri: callbackUri }),
      });
      const url = res?.authorize_url || res?.authorization_url;
      if (res?.needs_manual_callback && url) {
        setShowConnect(true);
        setManualFlow({
          provider: targetProvider,
          label: effectiveLabel,
          scope: targetScope,
          state: res?.state || "",
          authorizationUrl: url,
          redirectUri: res?.redirect_uri || "http://localhost:1455/auth/callback",
        });
        return;
      }
      if (url) {
        writePendingOAuthFlow({
          provider: targetProvider,
          label: effectiveLabel,
          scope: targetScope,
          state: res?.state || "",
          redirect_uri: res?.redirect_uri || callbackUri,
        });
        window.location.assign(url);
      }
      setShowConnect(false);
      setLabel("");
    } catch (err) {
      const code = errorCodeOf(err);
      const rawLower = String(
        err?.error?.message ||
          err?.response?.data?.error?.message ||
          err?.message ||
          "",
      ).toLowerCase();
      if (
        code === "oauth_client_not_configured" ||
        (rawLower.includes("client") &&
          (rawLower.includes("not configured") ||
            rawLower.includes("no oauth client")))
      ) {
        setNeedsClient(true);
      }
      setActionError(
        extractPoolError(
          err,
          "Failed to start OAuth connection.",
          meta.label,
        ),
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleCompleteManualCallback = () =>
    run(async () => {
      if (!manualFlow) return;
      const parsed = parseOAuthCallbackInput(
        manualCallbackInput,
        manualFlow.state,
      );
      if (parsed.error) {
        setActionError(
          extractPoolError(
            { message: parsed.error },
            "OAuth sign-in was declined.",
          ),
        );
        return;
      }
      if (!parsed.code) {
        setActionError(
          "Paste the full callback URL (including ?code=...) or authorization code to finish sign-in.",
        );
        return;
      }
      setSubmitting(true);
      try {
        await exchangeOAuth({
          code: parsed.code,
          state: parsed.state,
          provider: manualFlow.provider,
          label: manualFlow.label,
          scope: manualFlow.scope,
          redirectUri: manualFlow.redirectUri,
        });
        setManualFlow(null);
        setManualCallbackInput("");
        setShowConnect(false);
        setLabel("");
        setActionSuccess(
          `${providerMetaById(manualFlow.provider).label} account connected successfully.`,
        );
      } finally {
        setSubmitting(false);
      }
    }, "Failed to complete OAuth sign-in.");

  const handleSaveClient = () =>
    run(async () => {
      await saveOAuthClient({ provider, ...clientForm });
      setNeedsClient(false);
      setClientForm({ client_id: "", client_secret: "" });
      await connect(provider, label, scope, { skipClientPrecheck: true });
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
            Connect provider subscriptions via OAuth (OpenAI Codex, OpenRouter
            PKCE, Google Gemini, GitHub, xAI, and Kimi). Configure raw API keys
            under Gateway Providers.
          </Typography>
        </Box>
        <Button variant="contained" onClick={() => setShowConnect((v) => !v)}>
          {showConnect ? "Close" : "Connect OAuth Account"}
        </Button>
      </Stack>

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

      {showConnect && (
        <Box
          sx={{
            p: 2,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Stack spacing={2}>
            <Typography variant="subtitle2">Connect OAuth Account</Typography>
            {httpBlocked && (
              <Alert
                severity="info"
                data-testid="pool-oauth-https-required-alert"
              >
                Browser sign-in for {selectedProviderMeta.label} needs this app
                to be served over HTTPS on a public hostname (or localhost).
                Open the dashboard through its HTTPS URL, configure HOST_API per
                INSTALLATION.md, or use OpenAI Codex.
              </Alert>
            )}
            {!httpBlocked && missingClientConfig && (
              <Alert
                severity="info"
                data-testid="pool-oauth-client-required-alert"
              >
                Needs an OAuth app: register an OAuth client with{" "}
                {selectedProviderMeta.label} using callback URL{" "}
                {callbackUri || "/dashboard/gateway/accounts"} and save its
                Client ID and secret below before signing in.
              </Alert>
            )}
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
              <TextField
                select
                size="small"
                label="OAuth Provider"
                value={provider}
                onChange={(e) => {
                  setProvider(e.target.value);
                  setNeedsClient(false);
                  setActionError("");
                  setManualFlow(null);
                  setManualCallbackInput("");
                }}
                fullWidth
              >
                {OAUTH_PROVIDERS.map((p) => (
                  <MenuItem key={p.id} value={p.id}>
                    {p.label}
                  </MenuItem>
                ))}
              </TextField>
              <TextField
                size="small"
                label="Label"
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                placeholder="e.g. Team Codex Subscription"
                fullWidth
              />
              <TextField
                select
                size="small"
                label="Scope"
                value={scope}
                onChange={(e) => setScope(e.target.value)}
                fullWidth
              >
                <MenuItem value="personal">Personal</MenuItem>
                <MenuItem value="workspace_pool">Workspace</MenuItem>
              </TextField>
            </Stack>
            {showClientForm && !httpBlocked && (
              <Stack spacing={1} data-testid="pool-oauth-client-form">
                <Typography variant="body2">
                  Custom OAuth Client for {selectedProviderMeta.label}: add your
                  registered OAuth Client ID and optional Client Secret (for
                  PKCE) to continue.
                </Typography>
                <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                  <TextField
                    size="small"
                    label="Client ID"
                    value={clientForm.client_id}
                    onChange={(e) =>
                      setClientForm((f) => ({
                        ...f,
                        client_id: e.target.value,
                      }))
                    }
                    fullWidth
                  />
                  <TextField
                    size="small"
                    type="password"
                    label="Client secret"
                    value={clientForm.client_secret}
                    onChange={(e) =>
                      setClientForm((f) => ({
                        ...f,
                        client_secret: e.target.value,
                      }))
                    }
                    fullWidth
                  />
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleSaveClient}
                    disabled={!clientForm.client_id.trim() || submitting}
                  >
                    Save client
                  </Button>
                </Stack>
              </Stack>
            )}
            {manualFlow && (
              <Stack spacing={1.5} data-testid="oauth-manual-callback-form">
                <Alert severity="info">
                  Open the sign-in link below, complete authorization, then
                  paste the redirected callback URL (starting with{" "}
                  {manualFlow.redirectUri}) here to finish connecting.
                </Alert>
                <Box>
                  <Link
                    href={manualFlow.authorizationUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    data-testid="oauth-manual-auth-link"
                  >
                    Open {providerMetaById(manualFlow.provider).label} sign-in
                    page
                  </Link>
                </Box>
                <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                  <TextField
                    size="small"
                    label="Callback URL or authorization code"
                    value={manualCallbackInput}
                    onChange={(e) => setManualCallbackInput(e.target.value)}
                    placeholder="http://localhost:1455/auth/callback?code=...&state=..."
                    fullWidth
                  />
                  <Button
                    size="small"
                    variant="contained"
                    onClick={handleCompleteManualCallback}
                    disabled={!manualCallbackInput.trim() || submitting}
                  >
                    Complete sign-in
                  </Button>
                </Stack>
              </Stack>
            )}
            <Stack direction="row" spacing={1} justifyContent="flex-end">
              <Button
                size="small"
                onClick={() => {
                  setShowConnect(false);
                  setManualFlow(null);
                  setManualCallbackInput("");
                }}
              >
                Cancel
              </Button>
              <Button
                size="small"
                variant="contained"
                onClick={() => connect(provider, label, scope)}
                disabled={submitting || httpBlocked || missingClientConfig}
              >
                Continue with OAuth
              </Button>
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
      {actionSuccess && (
        <Alert severity="success" data-testid="oauth-callback-success">
          {actionSuccess}
        </Alert>
      )}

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
                  <Typography variant="body2" color="text.secondary">
                    No OAuth accounts connected yet.
                  </Typography>
                </TableCell>
              </TableRow>
            ) : (
              accounts.map((acc) => {
                const reconnectBlocked =
                  !callbackSupported &&
                  normalizeOAuthProviderId(acc.provider) !== "openai-codex";
                return (
                  <TableRow key={acc.id}>
                    <TableCell>
                      <Typography variant="body2">
                        {accountDisplayLabel(acc)}
                      </Typography>
                      {ownerLabel(acc) && (
                        <Typography variant="caption" color="text.secondary">
                          {ownerLabel(acc)}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell>{acc.provider}</TableCell>
                    <TableCell>
                      <TextField
                        select
                        size="small"
                        value={normalizeScopeValue(acc.scope)}
                        onChange={(e) =>
                          run(
                            () =>
                              updateAccount(acc.id, { scope: e.target.value }),
                            "Failed to change scope.",
                          )
                        }
                        inputProps={{
                          "aria-label": `Scope for ${accountDisplayLabel(acc)}`,
                        }}
                      >
                        <MenuItem value="personal">Personal</MenuItem>
                        <MenuItem value="workspace_pool">Workspace</MenuItem>
                      </TextField>
                    </TableCell>
                    <TableCell>
                      <Typography variant="caption">
                        {formatLimits(acc)}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Stack
                        direction="row"
                        spacing={0.5}
                        alignItems="center"
                        flexWrap="wrap"
                      >
                        {acc.needs_reconnect ||
                        acc.reauth_required ||
                        acc.status === "reauth_required" ? (
                          <Chip
                            size="small"
                            color="error"
                            label="Reconnect needed"
                          />
                        ) : (
                          <Chip
                            size="small"
                            color={acc.paused ? "warning" : "success"}
                            label={acc.paused ? "Paused" : "Active"}
                          />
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
                      <Stack
                        direction="row"
                        spacing={1}
                        justifyContent="flex-end"
                      >
                        {onInspectLogs && (
                          <Button
                            size="small"
                            onClick={() => onInspectLogs(acc.id)}
                          >
                            Logs
                          </Button>
                        )}
                        {acc.needs_reconnect ||
                        acc.reauth_required ||
                        acc.status === "reauth_required" ? (
                          <Button
                            size="small"
                            disabled={reconnectBlocked || submitting}
                            title={
                              reconnectBlocked
                                ? "Reconnect over HTTPS or localhost"
                                : undefined
                            }
                            onClick={() =>
                              connect(
                                acc.provider,
                                acc.label || "",
                                acc.scope || "personal",
                              )
                            }
                          >
                            Reconnect
                          </Button>
                        ) : (
                          <Button
                            size="small"
                            onClick={() =>
                              run(
                                () => refreshOAuth(acc.id),
                                "Failed to refresh the account.",
                              )
                            }
                          >
                            Refresh
                          </Button>
                        )}
                        <Button size="small" onClick={() => openLimits(acc)}>
                          Limits
                        </Button>
                        <Button
                          size="small"
                          onClick={() =>
                            run(
                              () => togglePaused(acc.id, !acc.paused),
                              "Failed to update the account.",
                            )
                          }
                        >
                          {acc.paused ? "Resume" : "Pause"}
                        </Button>
                        <Button
                          size="small"
                          color="error"
                          onClick={() =>
                            run(
                              () => removeAccount(acc.id),
                              "Failed to disconnect the account.",
                            )
                          }
                        >
                          Disconnect
                        </Button>
                      </Stack>
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <ClosableDialog
        open={Boolean(limitsFor)}
        onClose={() => setLimitsFor(null)}
        fullWidth
        maxWidth="xs"
      >
        <DialogTitle>Limits for {accountDisplayLabel(limitsFor)}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 1 }}>
            <TextField
              size="small"
              type="number"
              label="Daily token limit"
              helperText="0 or empty means no limit"
              value={limits.daily_token_cap}
              onChange={(e) =>
                setLimits((l) => ({ ...l, daily_token_cap: e.target.value }))
              }
            />
            <TextField
              size="small"
              type="number"
              label="Monthly USD limit"
              helperText="0 or empty means no limit"
              value={limits.monthly_usd_cap}
              onChange={(e) =>
                setLimits((l) => ({ ...l, monthly_usd_cap: e.target.value }))
              }
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setLimitsFor(null)}>Cancel</Button>
          <Button variant="contained" onClick={saveLimits}>
            Save limits
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
}

AccountPoolsPanel.propTypes = {
  onInspectLogs: PropTypes.func,
};
