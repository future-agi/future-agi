import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Chip from "@mui/material/Chip";
import Collapse from "@mui/material/Collapse";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { HOST_API } from "src/config-global";
import {
  OAUTH_SUBSCRIPTION_PROVIDERS,
  oauthProviderMetaFor,
  providerBrandAccent,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import {
  extractPoolError,
  isBrowserOAuthCallbackSupported,
  normalizeOAuthProviderId,
  useCreatePoolAccount,
  useExchangePoolOAuth,
  useSaveOAuthClientConfig,
  useStartPoolOAuth,
} from "./hooks/useAccountPools";
import { GATEWAY_MONO } from "../utils/fonts";

const SCOPE_CARDS = [
  {
    id: "workspace_pool",
    title: "Team Shared Pool",
    badge: "Team Pool",
    description:
      "Balanced across teammates with automatic prompt-cache affinity and 429 failover.",
  },
  {
    id: "personal",
    title: "Personal (Only me)",
    badge: "Only Me",
    description:
      "Isolated strictly to your own Gateway requests and Omega Console sessions.",
  },
];

function ProviderAvatar({ provider, size = 20 }) {
  const theme = useTheme();
  const brand = providerBrandFor(provider);
  const src = providerBrandSrc(brand, theme.palette.mode);
  if (src) {
    return (
      <Box
        component="img"
        src={src}
        alt=""
        sx={{ width: size, height: size, objectFit: "contain", flexShrink: 0 }}
      />
    );
  }
  const accent =
    providerBrandAccent(brand, theme.palette.mode) ||
    theme.palette.primary.main;
  const initials = (
    brand?.initials || String(provider || "AI").slice(0, 2)
  ).toUpperCase();
  return (
    <Box
      sx={{
        width: size,
        height: size,
        borderRadius: "4px",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: alpha(accent, 0.14),
        color: accent,
        flexShrink: 0,
      }}
    >
      <Typography variant="s3" fontWeight={600} sx={{ color: "inherit" }}>
        {initials}
      </Typography>
    </Box>
  );
}

ProviderAvatar.propTypes = {
  provider: PropTypes.string,
  size: PropTypes.number,
};

function resolveInitialScope(rawScope, canEdit, isCodex = false) {
  if (isCodex || !canEdit) return "personal";
  if (!rawScope) return "workspace_pool";
  const normalized = String(rawScope).trim().toLowerCase();
  if (normalized === "workspace" || normalized === "workspace_pool") {
    return "workspace_pool";
  }
  return "personal";
}

export default function AddPoolAccountDialog({
  open,
  onClose,
  canEdit = true,
  codexSignInEnabled = true,
  oauthClientConfigs = [],
  initialProvider = null,
  initialLabel = "",
  initialScope = null,
  defaultStrategy = "cache_sticky_balanced",
}) {
  const theme = useTheme();
  const [providerId, setProviderId] = useState("anthropic");
  const [scope, setScope] = useState(canEdit ? "workspace_pool" : "personal");
  const [label, setLabel] = useState("");
  const [oauthAccessToken, setOauthAccessToken] = useState("");
  const [oauthRefreshToken, setOauthRefreshToken] = useState("");
  const [customAuthUrl, setCustomAuthUrl] = useState("");
  const [customTokenUrl, setCustomTokenUrl] = useState("");
  const [oauthClientId, setOauthClientId] = useState("");
  const [oauthClientSecret, setOauthClientSecret] = useState("");
  const [showCliConnect, setShowCliConnect] = useState(false);
  const [showClientConfig, setShowClientConfig] = useState(false);
  const [oauthSession, setOauthSession] = useState(null);
  const [callbackUrlInput, setCallbackUrlInput] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const createAccount = useCreatePoolAccount();
  const startOAuth = useStartPoolOAuth();
  const exchangeOAuth = useExchangePoolOAuth();
  const saveClientConfig = useSaveOAuthClientConfig();

  const availableProviders = useMemo(
    () =>
      OAUTH_SUBSCRIPTION_PROVIDERS.filter(
        (prov) => prov.id !== "openai" || codexSignInEnabled,
      ),
    [codexSignInEnabled],
  );

  const selectedProviderMeta = useMemo(() => {
    const meta = oauthProviderMetaFor(providerId);
    if (meta && availableProviders.some((p) => p.id === meta.id)) {
      return meta;
    }
    return availableProviders[0] || OAUTH_SUBSCRIPTION_PROVIDERS[0];
  }, [providerId, availableProviders]);

  const savedClientConfig = useMemo(() => {
    const key = normalizeOAuthProviderId(
      selectedProviderMeta?.oauthProvider || selectedProviderMeta?.id,
    );
    if (!key || !Array.isArray(oauthClientConfigs)) return null;
    return (
      oauthClientConfigs.find(
        (c) => normalizeOAuthProviderId(c?.provider) === key,
      ) || null
    );
  }, [oauthClientConfigs, selectedProviderMeta]);

  useEffect(() => {
    if (!open) return;
    const matched = oauthProviderMetaFor(initialProvider);
    const found =
      matched && availableProviders.some((p) => p.id === matched.id)
        ? matched
        : availableProviders[0] || OAUTH_SUBSCRIPTION_PROVIDERS[0];
    setProviderId(found.id);
    setScope(resolveInitialScope(initialScope, canEdit, found.id === "openai"));
    setLabel(initialLabel || "");
    setErrorMsg("");
    setOauthSession(null);
    setCallbackUrlInput("");
    setOauthClientId("");
    setOauthClientSecret("");
    setCustomAuthUrl("");
    setCustomTokenUrl("");
    setShowCliConnect(false);
    setShowClientConfig(false);
  }, [
    open,
    initialProvider,
    initialLabel,
    initialScope,
    canEdit,
    availableProviders,
  ]);

  const prefilledClientKeyRef = useRef("");
  useEffect(() => {
    if (!open) {
      prefilledClientKeyRef.current = "";
      return;
    }
    const key = `${providerId}:${savedClientConfig?.client_id || ""}`;
    if (savedClientConfig?.client_id && prefilledClientKeyRef.current !== key) {
      prefilledClientKeyRef.current = key;
      setOauthClientId(savedClientConfig.client_id);
    }
  }, [open, providerId, savedClientConfig?.client_id]);

  const apiBase = String(
    HOST_API || (typeof window !== "undefined" ? window.location.origin : ""),
  ).replace(/\/+$/, "");
  const callbackUri = `${apiBase}/agentcc/account-pools/oauth/callback`;
  // Never fabricate `omega login <id>` when a provider has no supported CLI
  // subscription-token handoff (OME-1519).
  const cliCommand = selectedProviderMeta.cliCommand || null;

  const resetAndClose = () => {
    setErrorMsg("");
    setOauthSession(null);
    setCallbackUrlInput("");
    setLabel("");
    setOauthAccessToken("");
    setOauthRefreshToken("");
    setOauthClientId("");
    setOauthClientSecret("");
    setCustomAuthUrl("");
    setCustomTokenUrl("");
    setShowCliConnect(false);
    setShowClientConfig(false);
    onClose();
  };

  const handleProviderChange = (nextId) => {
    setProviderId(nextId);
    if (nextId === "openai") {
      setScope("personal");
    }
    setOauthSession(null);
    setCallbackUrlInput("");
    setOauthClientId("");
    setOauthClientSecret("");
    setCustomAuthUrl("");
    setCustomTokenUrl("");
    setErrorMsg("");
  };

  const isCodexProvider = selectedProviderMeta.id === "openai";
  const effectiveScope = isCodexProvider ? "personal" : scope;
  const callbackSupported =
    typeof window === "undefined"
      ? true
      : isBrowserOAuthCallbackSupported(window.location.href) &&
        isBrowserOAuthCallbackSupported(callbackUri);
  const httpBlocked = !callbackSupported && !isCodexProvider;
  const usesCustomClientId = Boolean(oauthClientId.trim());
  const isManualCallbackFlow = Boolean(
    oauthSession &&
      (oauthSession.needs_manual_callback ||
        (isCodexProvider && !usesCustomClientId) ||
        String(oauthSession.redirect_uri || "").includes("localhost:1455")),
  );

  const handleStartOAuth = async () => {
    setErrorMsg("");
    try {
      const resp = await startOAuth.mutateAsync({
        provider: selectedProviderMeta.oauthProvider || selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} OAuth`,
        scope: effectiveScope,
        client_id: oauthClientId.trim() || undefined,
        redirect_uri:
          isCodexProvider && !usesCustomClientId ? undefined : callbackUri,
        auth_url:
          selectedProviderMeta.id === "custom"
            ? customAuthUrl.trim() || undefined
            : undefined,
        token_url:
          selectedProviderMeta.id === "custom"
            ? customTokenUrl.trim() || undefined
            : undefined,
        strategy: defaultStrategy,
      });
      const authUrl = resp?.authorization_url || "";
      let missingClientId = false;
      if (authUrl) {
        try {
          const parsedAuth = new URL(authUrl);
          if (!parsedAuth.searchParams.get("client_id")) {
            missingClientId = true;
          }
        } catch {
          // Non-standard URL handled below.
        }
      }
      if (
        missingClientId &&
        !isCodexProvider &&
        selectedProviderMeta.id !== "openrouter"
      ) {
        setOauthSession(null);
        setShowClientConfig(true);
        setErrorMsg(
          `No workspace OAuth Client ID is configured for ${selectedProviderMeta.shortName} yet — add a Custom OAuth Client below${cliCommand ? " or connect via Terminal / CLI" : ""}.`,
        );
        return;
      }
      setOauthSession(resp);
      setCallbackUrlInput("");
      if (
        authUrl &&
        typeof window !== "undefined" &&
        (isCodexProvider || resp.needs_manual_callback)
      ) {
        window.open(authUrl, "_blank", "noopener,noreferrer");
      }
      enqueueSnackbar(
        isCodexProvider
          ? "OpenAI Codex sign-in opened — paste the redirect URL below to finish"
          : "OAuth2 PKCE authorization ready",
        { variant: "success" },
      );
    } catch (err) {
      const errCode =
        err?.response?.data?.error?.code || err?.error?.code || "";
      if (errCode === "oauth_client_not_configured") {
        setShowClientConfig(true);
      } else {
        setShowCliConnect(true);
      }
      setErrorMsg(
        extractPoolError(
          err,
          `No workspace OAuth Client ID is configured for ${selectedProviderMeta.shortName} yet — add a Custom OAuth Client below${cliCommand ? " or connect via Terminal / CLI" : ""}.`,
        ),
      );
    }
  };

  const handleCompleteCodexExchange = async () => {
    setErrorMsg("");
    const pasted = callbackUrlInput.trim();
    if (!pasted) {
      setErrorMsg(
        "Paste the full http://localhost:1455/auth/callback?code=... URL from your browser.",
      );
      return;
    }
    try {
      await exchangeOAuth.mutateAsync({
        callback_url: pasted,
        state: oauthSession?.state || undefined,
      });
      enqueueSnackbar(
        `${selectedProviderMeta.shortName} subscription connected`,
        { variant: "success" },
      );
      resetAndClose();
    } catch (err) {
      setErrorMsg(
        extractPoolError(
          err,
          "Could not complete Codex sign-in. Verify you pasted the full redirect URL and try again.",
        ),
      );
    }
  };

  const handleSaveClientConfig = async () => {
    setErrorMsg("");
    if (!oauthClientId.trim()) {
      setErrorMsg("Enter a Custom OAuth Client ID to save.");
      return;
    }
    try {
      await saveClientConfig.mutateAsync({
        provider: selectedProviderMeta.oauthProvider || selectedProviderMeta.id,
        client_id: oauthClientId.trim(),
        client_secret: oauthClientSecret.trim() || undefined,
        redirect_uri: callbackUri,
        auth_url:
          selectedProviderMeta.id === "custom"
            ? customAuthUrl.trim() || undefined
            : undefined,
        token_url:
          selectedProviderMeta.id === "custom"
            ? customTokenUrl.trim() || undefined
            : undefined,
      });
      setOauthClientSecret("");
      enqueueSnackbar(
        `Saved Custom OAuth Client for ${selectedProviderMeta.shortName}`,
        { variant: "success" },
      );
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to save Custom OAuth Client"));
    }
  };

  const handleConnectOAuthToken = async () => {
    setErrorMsg("");
    if (!oauthAccessToken.trim()) {
      setErrorMsg("Paste an OAuth access token from your CLI login.");
      return;
    }
    try {
      await createAccount.mutateAsync({
        provider: selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} OAuth`,
        auth_type: "oauth",
        scope: effectiveScope,
        oauth_access_token: oauthAccessToken.trim(),
        oauth_refresh_token: oauthRefreshToken.trim() || undefined,
        oauth_provider: selectedProviderMeta.oauthProvider || undefined,
        strategy: defaultStrategy,
      });
      enqueueSnackbar(
        `${selectedProviderMeta.shortName} OAuth subscription connected`,
        { variant: "success" },
      );
      resetAndClose();
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to connect OAuth session"));
    }
  };

  const busy =
    createAccount.isPending ||
    startOAuth.isPending ||
    exchangeOAuth.isPending ||
    saveClientConfig.isPending;

  const continueCtaLabel =
    selectedProviderMeta.continueLabel ||
    `Continue to ${selectedProviderMeta.shortName} Sign-In ↗`;

  return (
    <ClosableDialog
      open={open}
      onClose={busy ? undefined : resetAndClose}
      maxWidth="sm"
      fullWidth
      data-testid="add-pool-account-dialog"
    >
      <DialogTitle sx={{ pb: 1 }}>
        <Stack direction="row" alignItems="center" spacing={1.25}>
          <ProviderAvatar provider={selectedProviderMeta.id} size={24} />
          <Typography component="span" variant="m1" fontWeight={600}>
            Connect {selectedProviderMeta.name}
          </Typography>
        </Stack>
        <Typography
          component="span"
          variant="s1"
          color="text.secondary"
          sx={{ display: "block", mt: 0.5 }}
        >
          Sign in with OAuth2 PKCE. Tokens are encrypted with AES-256-GCM and
          auto-refreshed.
        </Typography>
      </DialogTitle>

      <DialogContent dividers sx={{ pt: 1.5 }}>
        <Stack spacing={2}>
          {errorMsg && <Alert severity="error">{errorMsg}</Alert>}

          {/* Provider selector (OAuth-only catalog) */}
          <TextField
            select
            size="small"
            label="Subscription Provider"
            value={selectedProviderMeta.id}
            onChange={(e) => handleProviderChange(e.target.value)}
            fullWidth
            inputProps={{ "data-testid": "pool-provider-select" }}
          >
            {availableProviders.map((prov) => (
              <MenuItem key={prov.id} value={prov.id}>
                <Stack direction="row" alignItems="center" spacing={1}>
                  <ProviderAvatar provider={prov.id} size={18} />
                  <Typography variant="s1">{prov.name}</Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>

          {/* Step 1: Scope & optional friendly label */}
          <Stack spacing={1.25} data-testid="pool-step-1-scope">
            <Typography variant="m3" fontWeight={600}>
              1. Choose who can use this subscription
            </Typography>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                gap: 1.25,
              }}
            >
              {SCOPE_CARDS.map((card) => {
                const cardDisabled =
                  card.id === "workspace_pool" && (!canEdit || isCodexProvider);
                const selected = effectiveScope === card.id;
                return (
                  <Box
                    key={card.id}
                    role="button"
                    tabIndex={cardDisabled ? -1 : 0}
                    data-testid={`pool-scope-option-${card.id}`}
                    aria-pressed={selected}
                    aria-disabled={cardDisabled || undefined}
                    onClick={() => {
                      if (!cardDisabled) setScope(card.id);
                    }}
                    onKeyDown={(e) => {
                      if (
                        !cardDisabled &&
                        (e.key === "Enter" || e.key === " ")
                      ) {
                        e.preventDefault();
                        setScope(card.id);
                      }
                    }}
                    sx={{
                      p: 1.25,
                      borderRadius: "8px",
                      cursor: cardDisabled ? "not-allowed" : "pointer",
                      opacity: cardDisabled ? 0.55 : 1,
                      border: "1px solid",
                      borderColor: selected ? "primary.main" : "divider",
                      bgcolor: selected
                        ? alpha(theme.palette.primary.main, 0.06)
                        : "background.paper",
                    }}
                  >
                    <Stack
                      direction="row"
                      alignItems="center"
                      justifyContent="space-between"
                      spacing={1}
                      sx={{ mb: 0.25 }}
                    >
                      <Typography variant="s1" fontWeight={600}>
                        {card.title}
                      </Typography>
                      <Chip
                        size="small"
                        label={card.badge}
                        color={selected ? "primary" : "default"}
                        variant={selected ? "filled" : "outlined"}
                      />
                    </Stack>
                    <Typography
                      variant="s3"
                      color="text.secondary"
                      sx={{ display: "block" }}
                    >
                      {card.description}
                    </Typography>
                  </Box>
                );
              })}
            </Box>

            <TextField
              size="small"
              label="Account Label (optional)"
              placeholder={`e.g. ${selectedProviderMeta.shortName} Max #2`}
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              fullWidth
              inputProps={{ "data-testid": "pool-account-label-input" }}
            />
          </Stack>

          {/* Step 2: Primary PKCE OAuth Sign-In */}
          <Stack spacing={1.25} data-testid="pool-step-2-signin">
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1}
            >
              <Typography variant="m3" fontWeight={600}>
                2. Sign in via OAuth2
              </Typography>
              {savedClientConfig?.configured && (
                <Chip
                  size="small"
                  color="success"
                  variant="outlined"
                  label="Custom OAuth Ready"
                />
              )}
            </Stack>

            {httpBlocked && (
              <Alert severity="info" data-testid="oauth-http-warning">
                {codexSignInEnabled
                  ? "Browser sign-in for this provider needs this app to be served over HTTPS on a public hostname (or localhost). Open the dashboard through its HTTPS URL, or use OpenAI Codex."
                  : "Browser sign-in for this provider needs this app to be served over HTTPS on a public hostname (or localhost). Open the dashboard through its HTTPS URL."}
              </Alert>
            )}

            <Button
              variant="contained"
              color="primary"
              fullWidth
              onClick={handleStartOAuth}
              disabled={busy || httpBlocked}
              data-testid="pool-start-oauth-btn"
            >
              {startOAuth.isPending ? "Preparing Sign-In..." : continueCtaLabel}
            </Button>

            {oauthSession && isManualCallbackFlow && (
              <Stack
                spacing={1.25}
                data-testid="pool-codex-callback-paste"
                sx={{
                  p: 1.5,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "primary.main",
                  bgcolor: alpha(theme.palette.primary.main, 0.04),
                }}
              >
                <Typography variant="s3" color="text.secondary">
                  After signing into OpenAI, your browser will redirect to
                  localhost:1455 — copy that full URL from the address bar and
                  paste it here.
                </Typography>
                <TextField
                  size="small"
                  label="Paste the redirect URL from your browser"
                  placeholder="http://localhost:1455/auth/callback?code=...&state=..."
                  value={callbackUrlInput}
                  onChange={(e) => setCallbackUrlInput(e.target.value)}
                  fullWidth
                  inputProps={{
                    "data-testid": "pool-oauth-callback-url-input",
                  }}
                />
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                  flexWrap="wrap"
                  useFlexGap
                >
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <Link
                      href={oauthSession.authorization_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      underline="always"
                      typography="s2"
                      sx={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.5,
                      }}
                    >
                      Open Login Again
                      <Iconify icon="solar:arrow-right-up-linear" width={14} />
                    </Link>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => {
                        navigator.clipboard?.writeText(
                          oauthSession.authorization_url,
                        );
                        enqueueSnackbar("Authorization URL copied", {
                          variant: "info",
                        });
                      }}
                    >
                      Copy URL
                    </Button>
                  </Stack>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={busy || !callbackUrlInput.trim()}
                    onClick={handleCompleteCodexExchange}
                    data-testid="pool-complete-codex-signin-btn"
                  >
                    {exchangeOAuth.isPending
                      ? "Completing Sign-In..."
                      : "Complete Codex Sign-In"}
                  </Button>
                </Stack>
              </Stack>
            )}

            {oauthSession && !isManualCallbackFlow && (
              <Alert
                severity="success"
                data-testid="pool-oauth-session-ready"
                sx={{ "& .MuiAlert-message": { width: "100%" } }}
              >
                <Typography variant="s1" fontWeight={600} sx={{ mb: 0.5 }}>
                  OAuth2 PKCE ({oauthSession.code_challenge_method || "S256"})
                  Ready
                </Typography>
                <Typography
                  variant="s3"
                  sx={{
                    display: "block",
                    fontFamily: GATEWAY_MONO,
                    wordBreak: "break-all",
                    mb: 1,
                  }}
                >
                  {oauthSession.authorization_url}
                </Typography>
                <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    component="a"
                    href={oauthSession.authorization_url}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Open Provider Login
                  </Button>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => {
                      navigator.clipboard?.writeText(
                        oauthSession.authorization_url,
                      );
                      enqueueSnackbar("Authorization URL copied", {
                        variant: "info",
                      });
                    }}
                  >
                    Copy URL
                  </Button>
                </Stack>
              </Alert>
            )}
          </Stack>

          {/* Quiet Collapsible Secondary Options */}
          <Stack spacing={1}>
            {/* Connect via Terminal / CLI (shown only when the provider has a supported CLI subscription handoff) */}
            {cliCommand && (
              <Box
                sx={{
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  overflow: "hidden",
                }}
              >
                <Button
                  fullWidth
                  size="small"
                  variant="text"
                  onClick={() => setShowCliConnect((v) => !v)}
                  data-testid="toggle-cli-connect-btn"
                  sx={{
                    justifyContent: "space-between",
                    px: 1.5,
                    py: 1,
                    color: "text.secondary",
                  }}
                  endIcon={
                    <Iconify
                      icon={
                        showCliConnect
                          ? "solar:alt-arrow-up-linear"
                          : "solar:alt-arrow-down-linear"
                      }
                      width={16}
                    />
                  }
                >
                  <Typography
                    variant="s1"
                    fontWeight={500}
                    color="text.primary"
                  >
                    Connect via Terminal / CLI
                  </Typography>
                </Button>
                <Collapse in={showCliConnect}>
                  <Stack spacing={1.25} sx={{ px: 1.5, pb: 1.5 }}>
                    <Typography variant="s3" color="text.secondary">
                      Run this in your terminal for device-flow or local Claude
                      Code / Codex CLI sessions:
                    </Typography>
                    <Stack
                      direction="row"
                      alignItems="center"
                      justifyContent="space-between"
                      spacing={1}
                      sx={{
                        px: 1.25,
                        py: 0.75,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: "divider",
                        bgcolor: "background.default",
                      }}
                    >
                      <Typography
                        variant="s3"
                        data-testid="pool-cli-command"
                        sx={{
                          fontFamily: GATEWAY_MONO,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {cliCommand}
                      </Typography>
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={() => {
                          navigator.clipboard?.writeText(cliCommand);
                          enqueueSnackbar("CLI command copied", {
                            variant: "info",
                          });
                        }}
                      >
                        Copy
                      </Button>
                    </Stack>

                    <TextField
                      size="small"
                      type="password"
                      label="OAuth Session Token (optional)"
                      placeholder="Paste OAuth token from CLI..."
                      value={oauthAccessToken}
                      onChange={(e) => setOauthAccessToken(e.target.value)}
                      fullWidth
                      inputProps={{
                        "data-testid": "pool-oauth-access-token-input",
                      }}
                    />

                    <TextField
                      size="small"
                      type="password"
                      label="OAuth Refresh Token (optional)"
                      placeholder="rt_..."
                      value={oauthRefreshToken}
                      onChange={(e) => setOauthRefreshToken(e.target.value)}
                      fullWidth
                    />

                    {oauthAccessToken.trim() && (
                      <Stack direction="row" justifyContent="flex-end">
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={busy}
                          onClick={handleConnectOAuthToken}
                          data-testid="pool-submit-cli-token-btn"
                        >
                          {createAccount.isPending
                            ? "Connecting..."
                            : "Save CLI OAuth Token"}
                        </Button>
                      </Stack>
                    )}
                  </Stack>
                </Collapse>
              </Box>
            )}

            {/* Custom OAuth Client */}
            <Box
              sx={{
                borderRadius: "8px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                overflow: "hidden",
              }}
            >
              <Button
                fullWidth
                size="small"
                variant="text"
                onClick={() => setShowClientConfig((v) => !v)}
                data-testid="toggle-oauth-client-config-btn"
                sx={{
                  justifyContent: "space-between",
                  px: 1.5,
                  py: 1,
                  color: "text.secondary",
                }}
                endIcon={
                  <Iconify
                    icon={
                      showClientConfig
                        ? "solar:alt-arrow-up-linear"
                        : "solar:alt-arrow-down-linear"
                    }
                    width={16}
                  />
                }
              >
                <Typography variant="s1" fontWeight={500} color="text.primary">
                  Custom OAuth Client
                </Typography>
              </Button>
              <Collapse in={showClientConfig}>
                <Stack spacing={1.25} sx={{ px: 1.5, pb: 1.5 }}>
                  <Typography variant="s3" color="text.secondary">
                    Callback URL:{" "}
                    <Box
                      component="code"
                      sx={{
                        fontFamily: GATEWAY_MONO,
                        px: 0.5,
                        py: 0.25,
                        borderRadius: "4px",
                        bgcolor: "action.hover",
                      }}
                    >
                      {callbackUri}
                    </Box>
                  </Typography>

                  <TextField
                    size="small"
                    label="OAuth Client ID"
                    placeholder="Enter enterprise OAuth2 client_id"
                    value={oauthClientId}
                    onChange={(e) => setOauthClientId(e.target.value)}
                    fullWidth
                    inputProps={{ "data-testid": "pool-oauth-client-id-input" }}
                  />

                  <TextField
                    size="small"
                    type="password"
                    label="OAuth Client Secret (optional for PKCE)"
                    placeholder="Encrypted at rest, never returned"
                    value={oauthClientSecret}
                    onChange={(e) => setOauthClientSecret(e.target.value)}
                    fullWidth
                    inputProps={{
                      "data-testid": "pool-oauth-client-secret-input",
                    }}
                  />

                  {selectedProviderMeta.id === "custom" && (
                    <Stack
                      direction={{ xs: "column", sm: "row" }}
                      spacing={1.25}
                    >
                      <TextField
                        size="small"
                        label="Authorization URL"
                        placeholder="https://idp.example.com/oauth2/authorize"
                        value={customAuthUrl}
                        onChange={(e) => setCustomAuthUrl(e.target.value)}
                        fullWidth
                      />
                      <TextField
                        size="small"
                        label="Token URL"
                        placeholder="https://idp.example.com/oauth2/token"
                        value={customTokenUrl}
                        onChange={(e) => setCustomTokenUrl(e.target.value)}
                        fullWidth
                      />
                    </Stack>
                  )}

                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent={canEdit ? "flex-end" : "space-between"}
                    spacing={1}
                  >
                    {!canEdit && (
                      <Typography variant="s3" color="text.secondary">
                        Only organization admins can save workspace OAuth client
                        apps.
                      </Typography>
                    )}
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={handleSaveClientConfig}
                      disabled={!canEdit || busy || !oauthClientId.trim()}
                      data-testid="save-oauth-client-config-btn"
                    >
                      Save Custom OAuth Client
                    </Button>
                  </Stack>
                </Stack>
              </Collapse>
            </Box>
          </Stack>
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 1.5 }}>
        <Button onClick={resetAndClose} disabled={busy}>
          Cancel
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

AddPoolAccountDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  canEdit: PropTypes.bool,
  codexSignInEnabled: PropTypes.bool,
  oauthClientConfigs: PropTypes.array,
  initialProvider: PropTypes.string,
  initialLabel: PropTypes.string,
  initialScope: PropTypes.string,
  defaultStrategy: PropTypes.string,
};
