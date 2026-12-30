import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Collapse from "@mui/material/Collapse";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { HOST_API } from "src/config-global";
import { replayBlockProps } from "src/utils/replay-block";
import {
  OAUTH_SUBSCRIPTION_PROVIDERS,
  oauthProviderMetaFor,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import {
  extractPoolError,
  isBrowserOAuthCallbackSupported,
  normalizeOAuthProviderId,
  OAUTH_CLIENT_DELETE_AVAILABLE,
  parseOAuthCallbackInput,
  useCreatePoolAccount,
  useDeleteOAuthClientConfig,
  useExchangePoolOAuth,
  useSaveOAuthClientConfig,
  useStartPoolOAuth,
} from "./hooks/useAccountPools";
import { GATEWAY_MONO } from "../utils/fonts";
import { LogoMark, PageLink } from "../components/frame";

const BUILTIN_DEVICE_FLOW_PROVIDER_IDS = new Set([
  "github",
  "xai",
  "kimi",
  "qwen",
]);

const SCOPE_CARDS = [
  {
    id: "workspace_pool",
    title: "Team shared pool",
    badge: "Team pool",
    description:
      "Balanced across teammates with automatic prompt-cache affinity and 429 failover.",
  },
  {
    id: "personal",
    title: "Personal (Only me)",
    badge: "Only me",
    description:
      "Isolated strictly to your own Gateway requests and Omega Console sessions.",
  },
];

function ProviderAvatar({ provider, size = 20 }) {
  const theme = useTheme();
  const brand = providerBrandFor(provider);
  const src = providerBrandSrc(brand, theme.palette.mode);
  return (
    <LogoMark
      name={brand?.label || provider}
      src={src || undefined}
      size={size}
      initials={brand?.initials}
    />
  );
}

ProviderAvatar.propTypes = {
  provider: PropTypes.string,
  size: PropTypes.number,
};

function resolveInitialScope(rawScope, canEdit) {
  if (!canEdit) return "personal";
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
  oauthClientConfigs = [],
  initialProvider = null,
  initialLabel = "",
  initialScope = null,
  allowSharedCodex = false,
  defaultStrategy = "cache_sticky_balanced",
}) {
  const [providerId, setProviderId] = useState("anthropic");
  const [chosenScope, setScope] = useState(
    canEdit ? "workspace_pool" : "personal",
  );
  const [label, setLabel] = useState("");
  const [oauthAccessToken, setOauthAccessToken] = useState("");
  const [oauthRefreshToken, setOauthRefreshToken] = useState("");
  const [customAuthUrl, setCustomAuthUrl] = useState("");
  const [customTokenUrl, setCustomTokenUrl] = useState("");
  const [customBaseUrl, setCustomBaseUrl] = useState("");
  const [oauthClientId, setOauthClientId] = useState("");
  const [oauthClientSecret, setOauthClientSecret] = useState("");
  const [showCliConnect, setShowCliConnect] = useState(false);
  // null until the user opens or closes the section: it then starts open for
  // a provider that needs its own OAuth app.
  const [clientConfigChoice, setClientConfigChoice] = useState(null);
  const [oauthSession, setOauthSession] = useState(null);
  const [callbackUrlInput, setCallbackUrlInput] = useState("");
  const [devicePolling, setDevicePolling] = useState(false);
  const [deviceChecking, setDeviceChecking] = useState(false);
  const [deviceStatusMsg, setDeviceStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const createAccount = useCreatePoolAccount();
  const startOAuth = useStartPoolOAuth();
  const exchangeOAuth = useExchangePoolOAuth();
  const saveClientConfig = useSaveOAuthClientConfig();
  const deleteClientConfig = useDeleteOAuthClientConfig();

  const deviceTimerRef = useRef(null);
  const deviceIntervalSecRef = useRef(5);
  const devicePollTokenRef = useRef(0);
  const deviceInFlightRef = useRef(false);
  const deviceRetryCountRef = useRef(0);
  const exchangeMutateRef = useRef(exchangeOAuth.mutateAsync);
  const pollDeviceRef = useRef(null);
  const onDeviceConnectedRef = useRef(null);

  useEffect(() => {
    exchangeMutateRef.current = exchangeOAuth.mutateAsync;
  }, [exchangeOAuth.mutateAsync]);

  const stopDevicePolling = useCallback(() => {
    devicePollTokenRef.current += 1;
    if (deviceTimerRef.current) {
      clearTimeout(deviceTimerRef.current);
      deviceTimerRef.current = null;
    }
    deviceInFlightRef.current = false;
    deviceRetryCountRef.current = 0;
    setDevicePolling(false);
    setDeviceChecking(false);
    setDeviceStatusMsg("");
  }, []);

  useEffect(() => () => stopDevicePolling(), [stopDevicePolling]);

  const selectedProviderMeta = useMemo(
    () => oauthProviderMetaFor(providerId) || OAUTH_SUBSCRIPTION_PROVIDERS[0],
    [providerId],
  );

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
    if (!open) {
      stopDevicePolling();
      return;
    }
    stopDevicePolling();
    const found =
      oauthProviderMetaFor(initialProvider) || OAUTH_SUBSCRIPTION_PROVIDERS[0];
    setProviderId(found.id);
    setScope(resolveInitialScope(initialScope, canEdit));
    setLabel(initialLabel || "");
    setErrorMsg("");
    setOauthSession(null);
    setCallbackUrlInput("");
    setOauthClientId("");
    setOauthClientSecret("");
    setCustomAuthUrl("");
    setCustomTokenUrl("");
    setCustomBaseUrl("");
    setShowCliConnect(false);
    setClientConfigChoice(null);
  }, [
    open,
    initialProvider,
    initialLabel,
    initialScope,
    canEdit,
    stopDevicePolling,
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

  const resetAndClose = useCallback(() => {
    stopDevicePolling();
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
    setCustomBaseUrl("");
    setShowCliConnect(false);
    setClientConfigChoice(null);
    onClose();
  }, [onClose, stopDevicePolling]);

  useEffect(() => {
    onDeviceConnectedRef.current = () => {
      enqueueSnackbar(
        `${selectedProviderMeta.shortName} subscription connected`,
        { variant: "success" },
      );
      resetAndClose();
    };
  }, [resetAndClose, selectedProviderMeta.shortName]);

  pollDeviceRef.current = async (state, expectedToken) => {
    if (
      !state ||
      expectedToken !== devicePollTokenRef.current ||
      deviceInFlightRef.current
    ) {
      return;
    }
    if (deviceTimerRef.current) {
      clearTimeout(deviceTimerRef.current);
      deviceTimerRef.current = null;
    }
    deviceInFlightRef.current = true;
    setDeviceChecking(true);
    try {
      const res = await exchangeMutateRef.current({ state });
      if (expectedToken !== devicePollTokenRef.current) return;
      if (res?.pending) {
        deviceRetryCountRef.current = 0;
        const parsedInterval = Number(res.interval);
        let nextInterval = deviceIntervalSecRef.current;
        if (Number.isFinite(parsedInterval) && parsedInterval > 0) {
          nextInterval = Math.max(2, parsedInterval);
        } else if (res.status === "slow_down") {
          nextInterval = deviceIntervalSecRef.current + 5;
        }
        deviceIntervalSecRef.current = nextInterval;
        setDeviceStatusMsg(
          res.status === "slow_down"
            ? `Waiting for provider confirmation (checking every ${nextInterval}s)...`
            : `Waiting for you to approve sign-in (checking every ${nextInterval}s)...`,
        );
        deviceInFlightRef.current = false;
        setDeviceChecking(false);
        deviceTimerRef.current = setTimeout(() => {
          pollDeviceRef.current?.(state, expectedToken);
        }, nextInterval * 1000);
        return;
      }
      stopDevicePolling();
      onDeviceConnectedRef.current?.();
    } catch (err) {
      if (expectedToken !== devicePollTokenRef.current) return;
      const httpStatus = Number(
        err?.response?.status ??
          (typeof err?.status === "number" ? err.status : 0),
      );
      const errCode = String(
        err?.response?.data?.error?.code || err?.error?.code || err?.code || "",
      );
      const hasBackendBody = Boolean(
        err?.response?.data?.error || err?.response?.data?.message,
      );
      const isTransient =
        httpStatus >= 500 ||
        (!httpStatus &&
          !hasBackendBody &&
          (errCode === "ERR_NETWORK" ||
            errCode === "ECONNABORTED" ||
            err instanceof TypeError));
      if (isTransient && deviceRetryCountRef.current < 3) {
        deviceRetryCountRef.current += 1;
        const retrySec = Math.max(5, deviceIntervalSecRef.current);
        setDeviceStatusMsg(
          `Temporary connection issue — retrying in ${retrySec}s (attempt ${deviceRetryCountRef.current}/3)...`,
        );
        deviceInFlightRef.current = false;
        setDeviceChecking(false);
        deviceTimerRef.current = setTimeout(() => {
          pollDeviceRef.current?.(state, expectedToken);
        }, retrySec * 1000);
        return;
      }
      stopDevicePolling();
      setErrorMsg(
        extractPoolError(
          err,
          "Device sign-in could not be completed. Start sign-in again.",
        ),
      );
    }
  };

  const startDevicePolling = useCallback(
    (state, initialIntervalSec) => {
      stopDevicePolling();
      if (!state) return;
      const intervalSec = Math.max(2, Number(initialIntervalSec) || 5);
      deviceIntervalSecRef.current = intervalSec;
      const token = devicePollTokenRef.current;
      setDevicePolling(true);
      setDeviceStatusMsg(
        `Waiting for you to approve sign-in (checking every ${intervalSec}s)...`,
      );
      deviceTimerRef.current = setTimeout(() => {
        pollDeviceRef.current?.(state, token);
      }, intervalSec * 1000);
    },
    [stopDevicePolling],
  );

  const handleProviderChange = (nextId) => {
    stopDevicePolling();
    setProviderId(nextId);
    setClientConfigChoice(null);
    setOauthSession(null);
    setCallbackUrlInput("");
    setOauthClientId("");
    setOauthClientSecret("");
    setCustomAuthUrl("");
    setCustomTokenUrl("");
    setCustomBaseUrl("");
    setErrorMsg("");
  };

  const isCodexProvider = selectedProviderMeta.id === "openai";
  // The server refuses a team-shared Codex account until the pool policy
  // allows it, so Codex is personal until then.
  const codexTeamBlocked = isCodexProvider && !allowSharedCodex;
  const scope = codexTeamBlocked ? "personal" : chosenScope;
  const needsClientApp = Boolean(
    selectedProviderMeta.requiresCustomOAuthClient &&
      !savedClientConfig?.configured &&
      !savedClientConfig?.client_id,
  );
  const clientIdMissing = needsClientApp && !oauthClientId.trim();
  const showClientConfig = clientConfigChoice ?? needsClientApp;
  const isClaudeProvider = selectedProviderMeta.id === "anthropic";
  const isDeviceFlowProvider = BUILTIN_DEVICE_FLOW_PROVIDER_IDS.has(
    selectedProviderMeta.id,
  );
  const hasBuiltInNoRedirectClient =
    isCodexProvider || isClaudeProvider || isDeviceFlowProvider;
  const hasBuiltInManualClient = isCodexProvider || isClaudeProvider;
  const callbackSupported =
    typeof window === "undefined"
      ? true
      : isBrowserOAuthCallbackSupported(window.location.href) &&
        isBrowserOAuthCallbackSupported(callbackUri);
  const httpBlocked = !callbackSupported && !hasBuiltInNoRedirectClient;
  const usesCustomClientId = Boolean(oauthClientId.trim());
  const isDeviceCodeSession = oauthSession?.flow === "device_code";
  const isManualCallbackFlow = Boolean(
    oauthSession &&
      !isDeviceCodeSession &&
      (oauthSession.needs_manual_callback ||
        (hasBuiltInManualClient && !usesCustomClientId) ||
        String(oauthSession.redirect_uri || "").includes("localhost:1455") ||
        String(oauthSession.redirect_uri || "").includes(
          "console.anthropic.com/oauth/code/callback",
        )),
  );

  const handleStartOAuth = async () => {
    stopDevicePolling();
    setErrorMsg("");
    try {
      const resp = await startOAuth.mutateAsync({
        provider: selectedProviderMeta.oauthProvider || selectedProviderMeta.id,
        label: label.trim() || `${selectedProviderMeta.shortName} OAuth`,
        scope,
        client_id: oauthClientId.trim() || undefined,
        redirect_uri:
          hasBuiltInNoRedirectClient && !usesCustomClientId
            ? undefined
            : callbackUri,
        auth_url:
          selectedProviderMeta.id === "custom"
            ? customAuthUrl.trim() || undefined
            : undefined,
        token_url:
          selectedProviderMeta.id === "custom"
            ? customTokenUrl.trim() || undefined
            : undefined,
        base_url:
          selectedProviderMeta.id === "custom" ||
          selectedProviderMeta.id === "azure"
            ? customBaseUrl.trim() || undefined
            : undefined,
        strategy: defaultStrategy,
      });
      if (resp?.flow === "device_code") {
        const intervalSec = Math.max(2, Number(resp.interval) || 5);
        setOauthSession({ ...resp, flow: "device_code" });
        setCallbackUrlInput("");
        enqueueSnackbar(
          "Device code ready — enter the code at the provider page to finish",
          { variant: "success" },
        );
        startDevicePolling(resp.state, intervalSec);
        return;
      }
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
        !isClaudeProvider &&
        selectedProviderMeta.id !== "openrouter"
      ) {
        setOauthSession(null);
        setClientConfigChoice(true);
        setErrorMsg(
          `No workspace OAuth Client ID is configured for ${selectedProviderMeta.shortName} yet — add a Custom OAuth Client below${cliCommand ? " or connect via Terminal / CLI" : ""}.`,
        );
        return;
      }
      setOauthSession(resp);
      setCallbackUrlInput("");
      const opensManualSignIn =
        !usesCustomClientId || Boolean(resp.needs_manual_callback);
      if (
        authUrl &&
        typeof window !== "undefined" &&
        ((hasBuiltInManualClient && !usesCustomClientId) ||
          resp.needs_manual_callback)
      ) {
        window.open(authUrl, "_blank", "noopener,noreferrer");
      }
      let readySnackbar = "OAuth2 PKCE authorization ready";
      if (isCodexProvider && opensManualSignIn) {
        readySnackbar =
          "OpenAI Codex sign-in opened — paste the redirect URL below to finish";
      } else if (isClaudeProvider && opensManualSignIn) {
        readySnackbar =
          "Claude sign-in opened — paste the authentication code below to finish";
      }
      enqueueSnackbar(readySnackbar, { variant: "success" });
    } catch (err) {
      const errCode =
        err?.response?.data?.error?.code || err?.error?.code || "";
      if (errCode === "oauth_client_not_configured") {
        setClientConfigChoice(true);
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

  const handleCompleteManualExchange = async () => {
    setErrorMsg("");
    const pasted = callbackUrlInput.trim();
    if (!pasted) {
      setErrorMsg(
        isClaudeProvider
          ? "Paste the authentication code (code#state) shown after signing into Claude."
          : "Paste the full http://localhost:1455/auth/callback?code=... URL from your browser.",
      );
      return;
    }
    const sessionState = String(oauthSession?.state || "").trim();
    let payload;
    if (/^https?:\/\//i.test(pasted)) {
      payload = {
        callback_url: pasted,
        state: sessionState || undefined,
      };
    } else {
      const parsed = parseOAuthCallbackInput(pasted, sessionState);
      if (
        pasted.includes("#") &&
        sessionState &&
        parsed.state &&
        parsed.state !== sessionState
      ) {
        setErrorMsg(
          "The pasted authentication state does not match this sign-in session. Start sign-in again.",
        );
        return;
      }
      if (!parsed.code) {
        setErrorMsg("Paste a valid authentication code or callback URL.");
        return;
      }
      payload = {
        code: parsed.code,
        state: parsed.state || sessionState || undefined,
      };
    }
    try {
      await exchangeOAuth.mutateAsync(payload);
      enqueueSnackbar(
        `${selectedProviderMeta.shortName} subscription connected`,
        { variant: "success" },
      );
      resetAndClose();
    } catch (err) {
      setErrorMsg(
        extractPoolError(
          err,
          isClaudeProvider
            ? "Could not complete Claude sign-in. Verify you pasted the full authentication code and try again."
            : "Could not complete Codex sign-in. Verify you pasted the full redirect URL and try again.",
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
      setClientConfigChoice(true);
      enqueueSnackbar(
        `Saved Custom OAuth Client for ${selectedProviderMeta.shortName}`,
        { variant: "success" },
      );
    } catch (err) {
      setErrorMsg(extractPoolError(err, "Failed to save Custom OAuth Client"));
    }
  };

  const handleDeleteClientConfig = async () => {
    setErrorMsg("");
    try {
      const result = await deleteClientConfig.mutateAsync(
        selectedProviderMeta.oauthProvider || selectedProviderMeta.id,
      );
      if (result?.supported === false) {
        enqueueSnackbar("This server cannot remove a saved OAuth client yet.", {
          variant: "error",
        });
        return;
      }
      setOauthClientId("");
      setOauthClientSecret("");
      enqueueSnackbar(
        `Removed the OAuth client for ${selectedProviderMeta.shortName}`,
        { variant: "success" },
      );
    } catch (err) {
      setErrorMsg(
        extractPoolError(err, "Failed to remove the saved OAuth client"),
      );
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
        scope,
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
    (exchangeOAuth.isPending && !isDeviceCodeSession) ||
    saveClientConfig.isPending ||
    deleteClientConfig.isPending;

  const continueCtaLabel =
    selectedProviderMeta.continueLabel ||
    `Continue to ${selectedProviderMeta.shortName} sign-in`;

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
            label="Subscription provider"
            value={selectedProviderMeta.id}
            onChange={(e) => handleProviderChange(e.target.value)}
            fullWidth
            inputProps={{ "data-testid": "pool-provider-select" }}
          >
            {OAUTH_SUBSCRIPTION_PROVIDERS.map((prov) => (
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
                  card.id === "workspace_pool" &&
                  (!canEdit || codexTeamBlocked);
                const selected = scope === card.id;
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
                      borderRadius: 1,
                      cursor: cardDisabled ? "not-allowed" : "pointer",
                      opacity: cardDisabled ? 0.55 : 1,
                      border: "1px solid",
                      borderColor: selected ? "text.primary" : "divider",
                      bgcolor: selected
                        ? "action.selected"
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
                        variant="outlined"
                      />
                    </Stack>
                    <Typography
                      variant="s3"
                      color="text.secondary"
                      sx={{ display: "block" }}
                    >
                      {card.description}
                    </Typography>
                    {card.id === "workspace_pool" &&
                      canEdit &&
                      codexTeamBlocked && (
                        <Typography
                          variant="s3"
                          sx={{ display: "block", mt: 0.5 }}
                          data-testid="codex-sharing-hint"
                        >
                          To share a Codex subscription with the team, turn on
                          Codex sharing in the pool policy first.
                        </Typography>
                      )}
                  </Box>
                );
              })}
            </Box>

            <TextField
              size="small"
              label="Account label (optional)"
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
                  variant="outlined"
                  label="Custom OAuth ready"
                />
              )}
            </Stack>

            {httpBlocked && (
              <Alert severity="info" data-testid="oauth-http-warning">
                Browser sign-in needs HTTPS on a public hostname (or localhost).
                Open the dashboard over HTTPS, or use Claude, OpenAI Codex or a
                device-flow provider.
              </Alert>
            )}

            {/* Once a sign-in is under way, its own step holds the primary
                action, so starting again steps down to outlined. */}
            {oauthSession ? (
              <Button
                variant="outlined"
                color="inherit"
                fullWidth
                onClick={handleStartOAuth}
                disabled={busy || httpBlocked || clientIdMissing}
                data-testid="pool-start-oauth-btn"
              >
                {startOAuth.isPending ? "Preparing sign-in…" : continueCtaLabel}
              </Button>
            ) : (
              <Button
                variant="contained"
                color="primary"
                fullWidth
                onClick={handleStartOAuth}
                disabled={busy || httpBlocked || clientIdMissing}
                data-testid="pool-start-oauth-btn"
              >
                {startOAuth.isPending ? "Preparing sign-in…" : continueCtaLabel}
              </Button>
            )}

            {clientIdMissing && (
              <Typography
                variant="s3"
                color="text.secondary"
                data-testid="oauth-client-required"
              >
                {`${selectedProviderMeta.shortName} sign-in uses your own OAuth app. Enter its client ID below first.`}
              </Typography>
            )}

            {oauthSession && isDeviceCodeSession && (
              <Stack
                spacing={1.25}
                data-testid="pool-device-flow-box"
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography variant="s3" color="text.secondary">
                  Open {selectedProviderMeta.shortName}&apos;s verification page
                  and enter this code to finish signing in.
                </Typography>
                {oauthSession.user_code && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                    sx={{
                      px: 1.5,
                      py: 1,
                      borderRadius: "6px",
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: "background.paper",
                    }}
                  >
                    <Typography
                      variant="m1"
                      fontWeight={600}
                      data-testid="pool-device-user-code"
                      sx={{
                        fontFamily: GATEWAY_MONO,
                        letterSpacing: 1.5,
                      }}
                    >
                      {oauthSession.user_code}
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => {
                        navigator.clipboard?.writeText(oauthSession.user_code);
                        enqueueSnackbar("Device code copied", {
                          variant: "info",
                        });
                      }}
                      data-testid="pool-device-copy-btn"
                    >
                      Copy Code
                    </Button>
                  </Stack>
                )}
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                  flexWrap="wrap"
                  useFlexGap
                >
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    component="a"
                    href={
                      oauthSession.verification_uri_complete ||
                      oauthSession.verification_uri ||
                      oauthSession.authorization_url
                    }
                    target="_blank"
                    rel="noopener noreferrer"
                    data-testid="pool-device-open-btn"
                  >
                    Open Verification Page ↗
                  </Button>
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={busy || deviceChecking || !devicePolling}
                    onClick={() => {
                      if (oauthSession?.state) {
                        pollDeviceRef.current?.(
                          oauthSession.state,
                          devicePollTokenRef.current,
                        );
                      }
                    }}
                    data-testid="pool-device-check-btn"
                  >
                    {deviceChecking ? "Checking…" : "Check sign-in status"}
                  </Button>
                </Stack>
                {deviceStatusMsg && (
                  <Typography variant="s3" color="text.secondary">
                    {deviceStatusMsg}
                  </Typography>
                )}
              </Stack>
            )}

            {oauthSession && isManualCallbackFlow && (
              <Stack
                spacing={1.25}
                data-testid="pool-codex-callback-paste"
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography variant="s3" color="text.secondary">
                  {isClaudeProvider
                    ? "After signing into Claude, copy the authentication code (code#state) shown on Anthropic's page and paste it below."
                    : "After signing into OpenAI, your browser will redirect to localhost:1455 — copy that full URL from the address bar and paste it here."}
                </Typography>
                <TextField
                  {...replayBlockProps()}
                  size="small"
                  label={
                    isClaudeProvider
                      ? "Paste the authentication code from Claude"
                      : "Paste the redirect URL from your browser"
                  }
                  placeholder={
                    isClaudeProvider
                      ? "code#state"
                      : "http://localhost:1455/auth/callback?code=...&state=..."
                  }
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
                    <PageLink
                      href={oauthSession.authorization_url}
                      typography="s2"
                    >
                      Open login again
                    </PageLink>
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
                    onClick={handleCompleteManualExchange}
                    data-testid="pool-complete-codex-signin-btn"
                  >
                    {exchangeOAuth.isPending
                      ? "Completing sign-in…"
                      : isClaudeProvider
                        ? "Complete Claude sign-in"
                        : "Complete Codex sign-in"}
                  </Button>
                </Stack>
              </Stack>
            )}

            {oauthSession && !isDeviceCodeSession && !isManualCallbackFlow && (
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
                    Open provider login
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
                  borderRadius: 1,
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
                      width={14}
                    />
                  }
                >
                  <Typography
                    variant="s1"
                    fontWeight={500}
                    color="text.primary"
                  >
                    Connect via terminal / CLI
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
                        borderRadius: 0.75,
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
                      label="OAuth session token (optional)"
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
                      label="OAuth refresh token (optional)"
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
                            : "Save CLI OAuth token"}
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
                borderRadius: 1,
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
                onClick={() => setClientConfigChoice(!showClientConfig)}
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
                    width={14}
                  />
                }
              >
                <Typography variant="s1" fontWeight={500} color="text.primary">
                  Custom OAuth client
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
                    label="OAuth client ID"
                    placeholder="Enter enterprise OAuth2 client_id"
                    value={oauthClientId}
                    onChange={(e) => setOauthClientId(e.target.value)}
                    fullWidth
                    inputProps={{ "data-testid": "pool-oauth-client-id-input" }}
                  />

                  <TextField
                    size="small"
                    type="password"
                    label="OAuth client secret (optional for PKCE)"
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

                  {(selectedProviderMeta.id === "custom" ||
                    selectedProviderMeta.id === "azure") && (
                    <TextField
                      size="small"
                      label={
                        selectedProviderMeta.id === "azure"
                          ? "Inference Base URL (required)"
                          : "Inference Base URL (optional)"
                      }
                      placeholder={
                        selectedProviderMeta.id === "azure"
                          ? "https://my-resource.openai.azure.com"
                          : "https://api.example.com/v1"
                      }
                      value={customBaseUrl}
                      onChange={(e) => setCustomBaseUrl(e.target.value)}
                      fullWidth
                      inputProps={{
                        "data-testid": "pool-custom-base-url-input",
                      }}
                    />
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
                    {OAUTH_CLIENT_DELETE_AVAILABLE &&
                      canEdit &&
                      savedClientConfig?.configured && (
                        <Button
                          size="small"
                          variant="outlined"
                          color="inherit"
                          onClick={handleDeleteClientConfig}
                          disabled={busy}
                          data-testid="delete-oauth-client-config-btn"
                        >
                          Remove saved client
                        </Button>
                      )}
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={handleSaveClientConfig}
                      disabled={!canEdit || busy || !oauthClientId.trim()}
                      data-testid="save-oauth-client-config-btn"
                    >
                      Save custom OAuth client
                    </Button>
                  </Stack>
                </Stack>
              </Collapse>
            </Box>
          </Stack>
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 1.5 }}>
        <Button
          variant="text"
          color="inherit"
          onClick={resetAndClose}
          disabled={busy}
        >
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
  oauthClientConfigs: PropTypes.array,
  initialProvider: PropTypes.string,
  initialLabel: PropTypes.string,
  initialScope: PropTypes.string,
  allowSharedCodex: PropTypes.bool,
  defaultStrategy: PropTypes.string,
};
