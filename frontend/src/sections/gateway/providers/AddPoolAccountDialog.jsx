import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Collapse from "@mui/material/Collapse";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Divider from "@mui/material/Divider";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import {
  OFFICIAL_16_PROVIDERS,
  providerBrandAccent,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import {
  extractPoolError,
  useCreatePoolAccount,
  useSaveOAuthClientConfig,
  useStartPoolOAuth,
} from "./hooks/useAccountPools";

const SCOPE_CARDS = [
  {
    id: "workspace_pool",
    title: "Team Shared",
    badge: "Workspace",
    description:
      "Balanced across teammates with automatic prompt-cache affinity and 429 failover.",
  },
  {
    id: "personal",
    title: "Personal (Only me)",
    badge: "Personal",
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
    providerBrandAccent(brand, theme.palette.mode) || theme.palette.primary.main;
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
        fontSize: Math.max(9, Math.floor(size * 0.48)),
        fontWeight: 600,
        bgcolor: alpha(accent, 0.14),
        color: accent,
        flexShrink: 0,
      }}
    >
      {initials}
    </Box>
  );
}

ProviderAvatar.propTypes = {
  provider: PropTypes.string,
  size: PropTypes.number,
};

function providerSupportsOAuth(prov) {
  return Boolean(prov?.authModes?.includes("oauth2") && prov?.oauthProvider);
}

export default function AddPoolAccountDialog({
  open,
  onClose,
  oauthClientConfigs = [],
  initialProvider = null,
  initialAuthTab = null,
  defaultStrategy = "oauth_first_api_fallback",
}) {
  const theme = useTheme();
  const [providerId, setProviderId] = useState("anthropic");
  const [authTab, setAuthTab] = useState("oauth2");
  const [scope, setScope] = useState("workspace_pool");
  const [label, setLabel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [oauthAccessToken, setOauthAccessToken] = useState("");
  const [oauthRefreshToken, setOauthRefreshToken] = useState("");
  const [oauthScopesText, setOauthScopesText] = useState("");
  const [tokenExpiryHours, setTokenExpiryHours] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [modelsText, setModelsText] = useState("");
  const [dailyTokenCap, setDailyTokenCap] = useState("");
  const [monthlyUsdCap, setMonthlyUsdCap] = useState("");
  const [priority, setPriority] = useState("100");
  const [weight, setWeight] = useState("100");
  const [customAuthUrl, setCustomAuthUrl] = useState("");
  const [customTokenUrl, setCustomTokenUrl] = useState("");
  const [oauthClientId, setOauthClientId] = useState("");
  const [oauthClientSecret, setOauthClientSecret] = useState("");
  const [showTokenLogin, setShowTokenLogin] = useState(true);
  const [showClientConfig, setShowClientConfig] = useState(false);
  const [oauthSession, setOauthSession] = useState(null);
  const [errorMsg, setErrorMsg] = useState("");

  const createAccount = useCreatePoolAccount();
  const startOAuth = useStartPoolOAuth();
  const saveClientConfig = useSaveOAuthClientConfig();

  const selectedProviderMeta = useMemo(
    () =>
      OFFICIAL_16_PROVIDERS.find((p) => p.id === providerId) ||
      OFFICIAL_16_PROVIDERS[0],
    [providerId],
  );
  const supportsOAuth = providerSupportsOAuth(selectedProviderMeta);

  const savedClientConfig = useMemo(() => {
    const key = selectedProviderMeta?.oauthProvider;
    if (!key || !Array.isArray(oauthClientConfigs)) return null;
    return oauthClientConfigs.find((c) => c.provider === key) || null;
  }, [oauthClientConfigs, selectedProviderMeta]);

  useEffect(() => {
    if (!open) return;
    const targetId = initialProvider || "anthropic";
    const found =
      OFFICIAL_16_PROVIDERS.find((p) => p.id === targetId) ||
      OFFICIAL_16_PROVIDERS[0];
    setProviderId(found.id);
    if (initialAuthTab === "api_key" || initialAuthTab === "oauth2") {
      setAuthTab(
        initialAuthTab === "oauth2" && !providerSupportsOAuth(found)
          ? "api_key"
          : initialAuthTab,
      );
    } else {
      setAuthTab(providerSupportsOAuth(found) ? "oauth2" : "api_key");
    }
    setErrorMsg("");
    setOauthSession(null);
  }, [open, initialProvider, initialAuthTab]);

  useEffect(() => {
    if (savedClientConfig?.client_id && !oauthClientId) {
      setOauthClientId(savedClientConfig.client_id);
    }
  }, [savedClientConfig, oauthClientId]);

  const origin =
    typeof window !== "undefined"
      ? window.location.origin
      : "http://127.0.0.1:4300";
  const callbackUri = `${origin}/agentcc/account-pools/oauth/callback`;
  const cliCommand = (
    selectedProviderMeta.cliCommand ||
    `omega auth login ${selectedProviderMeta.id} --gateway ${origin}`
  ).replace("<url>", origin);

  const resetAndClose = () => {
    setErrorMsg("");
    setOauthSession(null);
    setLabel("");
    setApiKey("");
    setOauthAccessToken("");
    setOauthRefreshToken("");
    setOauthScopesText("");
    setTokenExpiryHours("");
    setBaseUrl("");
    setModelsText("");
    setDailyTokenCap("");
    setMonthlyUsdCap("");
    setPriority("100");
    setWeight("100");
    setOauthClientSecret("");
    onClose();
  };

  const parsedModels = () =>
    modelsText
      .split(",")
      .map((m) => m.trim())
      .filter(Boolean);

  const parsedScopes = () =>
    oauthScopesText
      .split(/[,\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

  const handleProviderChange = (nextId) => {
    setProviderId(nextId);
    setOauthSession(null);
    setErrorMsg("");
    const found = OFFICIAL_16_PROVIDERS.find((p) => p.id === nextId);
    if (found) {
      setAuthTab(providerSupportsOAuth(found) ? "oauth2" : "api_key");
    }
  };

  const handleStartOAuth = async () => {
    setErrorMsg("");
    try {
      const resp = await startOAuth.mutateAsync({
        provider: selectedProviderMeta.oauthProvider || selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} OAuth`,
        scope,
        client_id: oauthClientId.trim() || undefined,
        redirect_uri: callbackUri,
        auth_url:
          selectedProviderMeta.id === "custom"
            ? customAuthUrl.trim()
            : undefined,
        token_url:
          selectedProviderMeta.id === "custom"
            ? customTokenUrl.trim()
            : undefined,
        models: parsedModels(),
        priority: Number(priority) || 100,
        weight: Number(weight) || 100,
        daily_token_cap: Number(dailyTokenCap) || 0,
        monthly_usd_cap: Number(monthlyUsdCap) || 0,
        strategy: defaultStrategy,
      });
      setOauthSession(resp);
      enqueueSnackbar("OAuth2 PKCE authorization flow ready", {
        variant: "success",
      });
    } catch (err) {
      setShowTokenLogin(true);
      setShowClientConfig(true);
      setErrorMsg(
        extractPoolError(
          err,
          "Workspace OAuth Client ID is not configured yet — connect immediately via OAuth Token / CLI Login below or save your Workspace OAuth Client ID.",
        ),
      );
    }
  };

  const handleSaveClientConfig = async () => {
    setErrorMsg("");
    if (!oauthClientId.trim()) {
      setErrorMsg("Enter a Workspace OAuth Client ID to save.");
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
        `Saved Workspace OAuth App for ${selectedProviderMeta.shortName}`,
        { variant: "success" },
      );
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to save OAuth Client ID"));
    }
  };

  const handleConnectOAuthToken = async () => {
    setErrorMsg("");
    if (!oauthAccessToken.trim()) {
      setErrorMsg("Paste an OAuth access token (from CLI login or provider OAuth).");
      return;
    }
    const hrs = Number(tokenExpiryHours);
    const tokenExpiresAt =
      Number.isFinite(hrs) && hrs > 0
        ? new Date(Date.now() + hrs * 3600 * 1000).toISOString()
        : undefined;
    try {
      await createAccount.mutateAsync({
        provider: selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} OAuth`,
        auth_type: "oauth",
        scope,
        oauth_access_token: oauthAccessToken.trim(),
        oauth_refresh_token: oauthRefreshToken.trim() || undefined,
        token_expires_at: tokenExpiresAt,
        oauth_provider: selectedProviderMeta.oauthProvider || undefined,
        oauth_scopes: parsedScopes(),
        base_url: baseUrl.trim() || undefined,
        models: parsedModels(),
        priority: Number(priority) || 100,
        weight: Number(weight) || 100,
        daily_token_cap: Number(dailyTokenCap) || 0,
        monthly_usd_cap: Number(monthlyUsdCap) || 0,
        strategy: defaultStrategy,
      });
      enqueueSnackbar(
        `${selectedProviderMeta.shortName} OAuth subscription connected`,
        { variant: "success" },
      );
      resetAndClose();
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to connect OAuth token"));
    }
  };

  const handleCreateApiKey = async () => {
    setErrorMsg("");
    if (!apiKey.trim()) {
      setErrorMsg("Enter an official API key to encrypt and connect.");
      return;
    }
    try {
      await createAccount.mutateAsync({
        provider: selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} API Key`,
        auth_type: "api_key",
        scope,
        api_key: apiKey.trim(),
        base_url: baseUrl.trim() || undefined,
        models: parsedModels(),
        priority: Number(priority) || 100,
        weight: Number(weight) || 100,
        daily_token_cap: Number(dailyTokenCap) || 0,
        monthly_usd_cap: Number(monthlyUsdCap) || 0,
        strategy: defaultStrategy,
      });
      enqueueSnackbar("API Key connected and encrypted", {
        variant: "success",
      });
      resetAndClose();
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to connect API key"));
    }
  };

  const busy =
    createAccount.isPending ||
    startOAuth.isPending ||
    saveClientConfig.isPending;

  const oauthCtaLabel =
    selectedProviderMeta.oauthCta ||
    `Continue with ${selectedProviderMeta.shortName} OAuth`;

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
          <Typography component="span" variant="h6" fontWeight={600}>
            Connect {selectedProviderMeta.shortName}
          </Typography>
        </Stack>
        <Typography
          component="span"
          variant="body2"
          color="text.secondary"
          sx={{ display: "block", mt: 0.5 }}
        >
          Encrypted with AES-256-GCM. Use OAuth subscriptions first and overflow
          to API keys automatically on 429 or soft caps.
        </Typography>
      </DialogTitle>

      <DialogContent dividers sx={{ pt: 1.5 }}>
        <Stack spacing={2}>
          {/* Provider selector */}
          <TextField
            select
            size="small"
            label="Provider"
            value={providerId}
            onChange={(e) => handleProviderChange(e.target.value)}
            fullWidth
            inputProps={{ "data-testid": "pool-provider-select" }}
          >
            {OFFICIAL_16_PROVIDERS.map((prov) => (
              <MenuItem key={prov.id} value={prov.id}>
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                  sx={{ width: "100%" }}
                >
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <ProviderAvatar provider={prov.id} size={18} />
                    <Typography variant="body2">{prov.name}</Typography>
                  </Stack>
                  <Typography variant="caption" color="text.secondary">
                    {prov.authBadge}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>

          {/* OAuth-First Segmented Control */}
          <Tabs
            value={authTab}
            onChange={(_, next) => {
              if (next === "oauth2" && !supportsOAuth) return;
              setAuthTab(next);
              setErrorMsg("");
              setOauthSession(null);
            }}
            variant="fullWidth"
            sx={{ borderBottom: 1, borderColor: "divider" }}
          >
            <Tab
              value="oauth2"
              disabled={!supportsOAuth}
              label={
                supportsOAuth
                  ? "OAuth Subscription (Recommended)"
                  : "OAuth (Not offered by provider)"
              }
              data-testid="pool-tab-oauth2"
            />
            <Tab
              value="api_key"
              label="API Key"
              data-testid="pool-tab-api-key"
            />
          </Tabs>

          {errorMsg && <Alert severity="error">{errorMsg}</Alert>}

          {/* Scope selector */}
          <Box>
            <Typography
              variant="subtitle2"
              fontWeight={600}
              sx={{ mb: 1, fontSize: 13 }}
            >
              Who can use this account?
            </Typography>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                gap: 1.25,
              }}
            >
              {SCOPE_CARDS.map((card) => {
                const selected = scope === card.id;
                return (
                  <Box
                    key={card.id}
                    role="button"
                    tabIndex={0}
                    data-testid={`pool-scope-option-${card.id}`}
                    aria-pressed={selected}
                    onClick={() => setScope(card.id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setScope(card.id);
                      }
                    }}
                    sx={{
                      p: 1.25,
                      borderRadius: "8px",
                      cursor: "pointer",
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
                      <Typography variant="subtitle2" fontWeight={600} fontSize={13}>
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
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: "block", lineHeight: 1.35 }}
                    >
                      {card.description}
                    </Typography>
                  </Box>
                );
              })}
            </Box>
          </Box>

          {authTab === "oauth2" ? (
            <Stack spacing={1.75} data-testid="pool-oauth-panel">
              {/* Primary 1-Click OAuth Flow */}
              <Box
                sx={{
                  p: 1.75,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor:
                    theme.palette.mode === "dark"
                      ? alpha(theme.palette.primary.main, 0.06)
                      : alpha(theme.palette.primary.main, 0.03),
                }}
              >
                <Stack spacing={1.25}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                  >
                    <Typography variant="subtitle2" fontWeight={600}>
                      1-Click Browser OAuth2 (PKCE S256)
                    </Typography>
                    {savedClientConfig?.configured && (
                      <Chip
                        size="small"
                        color="success"
                        variant="outlined"
                        label="Workspace App Ready"
                      />
                    )}
                  </Stack>
                  <Button
                    variant="contained"
                    color="primary"
                    fullWidth
                    onClick={handleStartOAuth}
                    disabled={busy}
                    data-testid="pool-start-oauth-btn"
                  >
                    {startOAuth.isPending ? "Preparing OAuth..." : oauthCtaLabel}
                  </Button>
                </Stack>
              </Box>

              {oauthSession && (
                <Alert
                  severity="success"
                  data-testid="pool-oauth-session-ready"
                  sx={{ "& .MuiAlert-message": { width: "100%" } }}
                >
                  <Typography variant="subtitle2" fontWeight={600} sx={{ mb: 0.5 }}>
                    OAuth2 PKCE ({oauthSession.code_challenge_method || "S256"}) Ready
                  </Typography>
                  <Typography
                    variant="caption"
                    sx={{
                      display: "block",
                      fontFamily: "monospace",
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

              <Divider>
                <Typography variant="caption" color="text.secondary">
                  OR CONNECT VIA OAUTH TOKEN / CLI LOGIN (WORKS IMMEDIATELY)
                </Typography>
              </Divider>

              {/* Option A: CLI / OAuth Token Login */}
              <Box
                sx={{
                  p: 1.5,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                }}
              >
                <Stack spacing={1.25}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                  >
                    <Typography variant="subtitle2" fontWeight={600} fontSize={13}>
                      Option A — CLI / OAuth Token Login
                    </Typography>
                    <Button
                      size="small"
                      variant="text"
                      onClick={() => setShowTokenLogin((v) => !v)}
                    >
                      {showTokenLogin ? "Hide" : "Show"}
                    </Button>
                  </Stack>

                  <Collapse in={showTokenLogin}>
                    <Stack spacing={1.25} sx={{ pt: 0.5 }}>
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
                          variant="caption"
                          sx={{
                            fontFamily: "monospace",
                            fontSize: 12,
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
                        label="Account Label"
                        placeholder={`e.g. ${selectedProviderMeta.shortName} Max OAuth #1`}
                        value={label}
                        onChange={(e) => setLabel(e.target.value)}
                        fullWidth
                        inputProps={{ "data-testid": "pool-account-label-input" }}
                      />

                      <TextField
                        size="small"
                        type="password"
                        label="OAuth Access Token"
                        placeholder="Paste OAuth bearer / setup-token..."
                        value={oauthAccessToken}
                        onChange={(e) => setOauthAccessToken(e.target.value)}
                        helperText="Stored encrypted as auth_type: oauth with OAuth badge & refresh lifecycle."
                        fullWidth
                        inputProps={{
                          "data-testid": "pool-oauth-access-token-input",
                        }}
                      />

                      <Stack direction={{ xs: "column", sm: "row" }} spacing={1.25}>
                        <TextField
                          size="small"
                          type="password"
                          label="OAuth Refresh Token (optional)"
                          placeholder="rt_..."
                          value={oauthRefreshToken}
                          onChange={(e) => setOauthRefreshToken(e.target.value)}
                          fullWidth
                        />
                        <TextField
                          size="small"
                          type="number"
                          label="Expires in (hours, opt.)"
                          placeholder="e.g. 24"
                          value={tokenExpiryHours}
                          onChange={(e) => setTokenExpiryHours(e.target.value)}
                          sx={{ minWidth: 160 }}
                        />
                      </Stack>

                      <TextField
                        size="small"
                        label="OAuth Scopes (optional)"
                        placeholder="e.g. user:inference, offline_access"
                        value={oauthScopesText}
                        onChange={(e) => setOauthScopesText(e.target.value)}
                        fullWidth
                      />
                    </Stack>
                  </Collapse>
                </Stack>
              </Box>

              {/* Option B: Collapsible Workspace OAuth App Config */}
              <Box
                sx={{
                  p: 1.5,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                }}
              >
                <Stack spacing={1}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                  >
                    <Typography variant="subtitle2" fontWeight={600} fontSize={13}>
                      Option B — Configure Workspace OAuth App (Client ID)
                    </Typography>
                    <Button
                      size="small"
                      variant="text"
                      onClick={() => setShowClientConfig((v) => !v)}
                      data-testid="toggle-oauth-client-config-btn"
                    >
                      {showClientConfig ? "Hide" : "Configure"}
                    </Button>
                  </Stack>

                  <Collapse in={showClientConfig}>
                    <Stack spacing={1.25} sx={{ pt: 0.75 }}>
                      <Typography variant="caption" color="text.secondary">
                        Callback URL (register in your provider&apos;s OAuth app):{" "}
                        <Box
                          component="code"
                          sx={{
                            fontFamily: "monospace",
                            px: 0.5,
                            py: 0.2,
                            borderRadius: "4px",
                            bgcolor: "action.hover",
                          }}
                        >
                          {callbackUri}
                        </Box>
                      </Typography>

                      <TextField
                        size="small"
                        label="Workspace OAuth Client ID"
                        placeholder="Enter OAuth2 client_id"
                        value={oauthClientId}
                        onChange={(e) => setOauthClientId(e.target.value)}
                        fullWidth
                        inputProps={{ "data-testid": "pool-oauth-client-id-input" }}
                      />

                      <TextField
                        size="small"
                        type="password"
                        label="OAuth Client Secret (optional for PKCE)"
                        placeholder="Encrypted at rest, never returned in GET"
                        value={oauthClientSecret}
                        onChange={(e) => setOauthClientSecret(e.target.value)}
                        fullWidth
                      />

                      {selectedProviderMeta.id === "custom" && (
                        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.25}>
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

                      <Stack direction="row" justifyContent="flex-end">
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={handleSaveClientConfig}
                          disabled={busy || !oauthClientId.trim()}
                          data-testid="save-oauth-client-config-btn"
                        >
                          Save Workspace OAuth App
                        </Button>
                      </Stack>
                    </Stack>
                  </Collapse>
                </Stack>
              </Box>
            </Stack>
          ) : (
            <Stack spacing={1.75} data-testid="pool-apikey-panel">
              <TextField
                size="small"
                label="Account Label"
                placeholder={`e.g. ${selectedProviderMeta.shortName} Overflow Key #1`}
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                fullWidth
                inputProps={{ "data-testid": "pool-account-label-input" }}
              />

              <TextField
                size="small"
                type="password"
                label="Official API Key"
                placeholder={selectedProviderMeta.placeholder}
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                helperText="Encrypted at rest using AES-256-GCM. Plaintext keys are never logged or returned."
                fullWidth
                required
                inputProps={{ "data-testid": "pool-api-key-input" }}
              />

              <TextField
                size="small"
                label="Models (optional, comma-separated)"
                placeholder={`Leave blank for defaults (${selectedProviderMeta.models.slice(0, 2).join(", ")})`}
                value={modelsText}
                onChange={(e) => setModelsText(e.target.value)}
                fullWidth
              />

              <TextField
                size="small"
                label="Custom Base URL (optional)"
                placeholder={
                  selectedProviderMeta.defaultBase || "https://api.example.com/v1"
                }
                value={baseUrl}
                onChange={(e) => setBaseUrl(e.target.value)}
                fullWidth
              />
            </Stack>
          )}

          {/* Optional caps & weights */}
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr 1fr", sm: "repeat(4, 1fr)" },
              gap: 1.25,
            }}
          >
            <TextField
              size="small"
              type="number"
              label="Priority"
              value={priority}
              onChange={(e) => setPriority(e.target.value)}
            />
            <TextField
              size="small"
              type="number"
              label="Weight"
              value={weight}
              onChange={(e) => setWeight(e.target.value)}
            />
            <TextField
              size="small"
              type="number"
              label="Daily Token Cap"
              placeholder="Unlimited"
              value={dailyTokenCap}
              onChange={(e) => setDailyTokenCap(e.target.value)}
            />
            <TextField
              size="small"
              type="number"
              label="Monthly USD Cap"
              placeholder="Unlimited"
              value={monthlyUsdCap}
              onChange={(e) => setMonthlyUsdCap(e.target.value)}
            />
          </Box>
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 1.5 }}>
        <Button onClick={resetAndClose} disabled={busy}>
          Cancel
        </Button>
        {authTab === "oauth2" ? (
          <Button
            variant="contained"
            color="primary"
            onClick={
              oauthAccessToken.trim()
                ? handleConnectOAuthToken
                : handleStartOAuth
            }
            disabled={busy}
            data-testid="pool-submit-btn"
          >
            {createAccount.isPending
              ? "Connecting..."
              : oauthAccessToken.trim()
                ? "Connect OAuth Token"
                : oauthCtaLabel}
          </Button>
        ) : (
          <Button
            variant="contained"
            color="primary"
            onClick={handleCreateApiKey}
            disabled={busy}
            data-testid="pool-submit-btn"
          >
            {createAccount.isPending ? "Connecting..." : "Test & Connect Key"}
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

AddPoolAccountDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  oauthProviders: PropTypes.array,
  oauthClientConfigs: PropTypes.array,
  initialProvider: PropTypes.string,
  initialAuthTab: PropTypes.string,
  defaultStrategy: PropTypes.string,
};
