import React, {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  useInRouterContext,
  useLocation,
  useSearchParams,
} from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Select from "@mui/material/Select";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Tab from "@mui/material/Tab";
import { CustomTabs } from "src/components/tabs/tabs";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import {
  gatewayEndpoint,
  gatewayPublishedPort,
} from "../utils/gatewayEndpoint";
import { GATEWAY_MONO } from "../utils/fonts";
import { GATEWAY_VIEWER_ACCOUNTS_REASON } from "../constants/gatewayAdmin";
import { useGatewayReadOnly } from "../hooks/useGatewayReadOnly";
import AccountPoolRow from "./AccountPoolRow";
import AddPoolAccountDialog from "./AddPoolAccountDialog";
import {
  FEATURED_OAUTH_PROVIDERS,
  MORE_OAUTH_PROVIDERS,
  OAUTH_SUBSCRIPTION_PROVIDERS,
  oauthProviderMetaFor,
  providerBrandAccent,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import useAccountPoolPolicy from "./hooks/useAccountPoolPolicy";
import {
  ACCOUNT_POOL_HEALTH_QUERY_KEY,
  ACCOUNT_POOL_MODELS_QUERY_KEY,
  ACCOUNT_POOLS_QUERY_KEY,
  extractPoolError,
  POOL_MODELS_ROUTES_AVAILABLE,
  useAccountPoolModels,
  useAccountPools,
  useDeletePoolAccount,
  useExchangePoolOAuth,
  useRefreshPoolModels,
  useRefreshPoolOAuth,
  useUpdatePoolAccount,
  useUpdatePoolPolicy,
} from "./hooks/useAccountPools";
import { canManagePoolAccount, refreshModelsToast } from "./refreshModelsToast";

// Django takes PUT /account-pools/policy and forwards strategy and
// fallback_to_byok to the gateway as POST /-/account-pools/policy, the method
// the gateway serves; it saves them only when the gateway took them. Codex
// workspace sharing (allow_shared_codex_subscriptions) is Django's own.
// The gateway's list always holds its policy; the saved copy Django answers
// with while the gateway is away does not, and then nothing can be changed.
const POOL_POLICY_AWAY_TOOLTIP =
  "The gateway did not answer, so this setting can't be changed now.";

// Every balancing strategy the gateway serves (accountpool.Strategy).
const BALANCING_OPTIONS = [
  { id: "cache_sticky_balanced", label: "Cache-Sticky Round Robin" },
  { id: "least_utilized", label: "Least Loaded" },
  { id: "priority_fallback", label: "Priority Failover" },
  { id: "round_robin", label: "Round Robin" },
  { id: "prefix_sticky", label: "Prefix-Sticky" },
  { id: "oauth_first_api_fallback", label: "OAuth First, API Fallback" },
];
const KNOWN_STRATEGIES = new Set(BALANCING_OPTIONS.map((opt) => opt.id));

// The saved strategy as the gateway reports it. A value this list does not
// know stays visible as its own option instead of reading as the default.
function normalizeStrategy(rawStrategy) {
  const value = typeof rawStrategy === "string" ? rawStrategy.trim() : "";
  return value || "cache_sticky_balanced";
}

function balancingOptionsFor(strategy) {
  return KNOWN_STRATEGIES.has(strategy)
    ? BALANCING_OPTIONS
    : [...BALANCING_OPTIONS, { id: strategy, label: strategy }];
}

const accountDisplayLabel = (acc) =>
  acc?.label || acc?.name || "Connected account";

function normalizeProviderKey(rawProvider) {
  const key = String(rawProvider || "")
    .trim()
    .toLowerCase();
  const meta = oauthProviderMetaFor(key);
  return meta ? meta.id : key || "custom";
}

function ProviderLogo({ providerId }) {
  const theme = useTheme();
  const brand = providerBrandFor(providerId);
  const src = providerBrandSrc(brand, theme.palette.mode);
  if (src) {
    return (
      <Box
        component="img"
        src={src}
        alt=""
        sx={{ width: 20, height: 20, objectFit: "contain", flexShrink: 0 }}
      />
    );
  }
  return (
    <Typography
      variant="s3"
      fontWeight={600}
      sx={{
        color: providerBrandAccent(brand, theme.palette.mode) || "primary.main",
      }}
    >
      {(
        brand?.initials || String(providerId || "AI").slice(0, 2)
      ).toUpperCase()}
    </Typography>
  );
}

ProviderLogo.propTypes = { providerId: PropTypes.string.isRequired };

function resolveClientGatewayUrl(queryClient) {
  const cached = queryClient?.getQueryData?.(["agentcc-gateways"]);
  const gw = Array.isArray(cached?.result) ? cached.result[0] : null;
  const runtimeConfig =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const reported =
    gw?.baseUrl ||
    gw?.base_url ||
    runtimeConfig.AGENTCC_GATEWAY_PUBLIC_URL ||
    "";
  if (reported) {
    const endpoint = gatewayEndpoint(reported, {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    if (endpoint.configured && endpoint.url) return endpoint.url;
  }
  const publishedPort = gatewayPublishedPort();
  if (typeof window !== "undefined" && publishedPort) {
    return `${window.location.protocol}//${window.location.hostname}:${publishedPort}/v1`;
  }
  return "http://127.0.0.1:8090/v1";
}

function ClientConnectDialog({ open, onClose, health, models }) {
  const [clientTab, setClientTab] = useState("claude");
  const queryClient = useQueryClient();
  const gatewayUrl = resolveClientGatewayUrl(queryClient).replace(/\/+$/, "");
  const baseV1 = gatewayUrl.endsWith("/v1") ? gatewayUrl : `${gatewayUrl}/v1`;
  const anthropicBase = baseV1.replace(/\/v1$/, "");

  const snippets = {
    claude: `export ANTHROPIC_BASE_URL="${anthropicBase}"\nexport ANTHROPIC_AUTH_TOKEN="<your-gateway-key>"\nclaude`,
    codex: `export OPENAI_BASE_URL="${baseV1}"\nexport OPENAI_API_KEY="<your-gateway-key>"\ncodex`,
    cursor: `OpenAI API Base URL: ${baseV1}\nAPI Key: <your-gateway-key>\n# Works in Cursor Settings → Models & Windsurf Custom Provider`,
    omega: `# Omega Console is auto-connected!\n# All ${health?.total_accounts ?? 0} connected accounts & ${models?.length ?? health?.models_available ?? 0} models are immediately available in Omega Agents & Playground.`,
  };

  const handleCopy = (text) => {
    navigator.clipboard?.writeText(text);
    enqueueSnackbar("Configuration copied to clipboard", {
      variant: "success",
    });
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      data-testid="client-connect-dialog"
    >
      <DialogTitle sx={{ pb: 1 }}>
        <Typography
          component="span"
          variant="m1"
          fontWeight={600}
          sx={{ display: "block" }}
        >
          Use in Claude Code, Codex, Cursor &amp; Omega
        </Typography>
        <Typography
          component="span"
          variant="s1"
          color="text.secondary"
          sx={{ display: "block" }}
        >
          Point your IDE or CLI at the AI Gateway to share OAuth subscriptions,
          prompt-cache affinity, and 429 failover.
        </Typography>
      </DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2}>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            <Chip
              size="small"
              label={`${health?.total_accounts ?? 0} connected accounts`}
              color="primary"
              variant="outlined"
            />
            <Chip
              size="small"
              label={`${models?.length ?? health?.models_available ?? 0} unlocked models`}
              variant="outlined"
            />
            <Chip
              size="small"
              label={`${Math.round(health?.cache_hit_rate_pct ?? 0)}% prompt cache hit`}
              color="success"
              variant="outlined"
            />
          </Stack>

          <CustomTabs
            value={clientTab}
            onChange={(_, v) => setClientTab(v)}
            variant="scrollable"
            allowScrollButtonsMobile
            sx={{ borderBottom: 1, borderColor: "divider" }}
          >
            <Tab value="claude" label="Claude Code" />
            <Tab value="codex" label="Codex / OpenAI SDK" />
            <Tab value="cursor" label="Cursor / Windsurf" />
            <Tab value="omega" label="Omega Console" />
          </CustomTabs>

          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.75,
              borderRadius: "8px",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.default",
              fontFamily: GATEWAY_MONO,
              overflowX: "auto",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
            }}
          >
            {snippets[clientTab]}
          </Box>
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 1.5 }}>
        <Button onClick={onClose}>Close</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={() => handleCopy(snippets[clientTab])}
          data-testid="copy-client-snippet-btn"
        >
          Copy Config
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ClientConnectDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  health: PropTypes.object,
  models: PropTypes.array,
};

const OAUTH_CALLBACK_PARAMS = [
  "oauth",
  "code",
  "state",
  "error",
  "error_description",
];
const MAX_OAUTH_ERROR_MESSAGE_LENGTH = 240;

function useOAuthCallbackLanding({
  searchString,
  callbackUrl,
  clearCallbackParams,
  onNotice,
}) {
  const queryClient = useQueryClient();
  const { mutateAsync: exchangeOAuthMutateAsync } = useExchangePoolOAuth();
  const handledCallbackKeyRef = useRef(null);
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const params = new URLSearchParams(searchString || "");
    const oauthOutcome = params.get("oauth");
    const code = params.get("code");
    const state = params.get("state");
    const oauthError = params.get("error");
    const oauthErrorDesc = params.get("error_description");
    const hasCallbackParam =
      Boolean(oauthOutcome) ||
      Boolean(oauthError) ||
      params.has("code") ||
      Boolean(code && state);
    if (!hasCallbackParam) return;

    const callbackKey = `${oauthOutcome || ""}|${code || ""}|${state || ""}|${oauthError || ""}|${oauthErrorDesc || ""}`;
    if (handledCallbackKeyRef.current === callbackKey) return;
    handledCallbackKeyRef.current = callbackKey;

    clearCallbackParams();

    if (oauthOutcome === "connected") {
      const msg = "Connected account OAuth sign-in completed.";
      onNotice({ severity: "success", message: msg });
      enqueueSnackbar(msg, { variant: "success" });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
      return;
    }

    if (oauthOutcome === "error") {
      const msg = "OAuth sign-in did not complete. Please try again.";
      onNotice({ severity: "error", message: msg });
      enqueueSnackbar(msg, { variant: "error" });
      return;
    }

    if (oauthError) {
      const msg = String(oauthErrorDesc || oauthError)
        .trim()
        .slice(0, MAX_OAUTH_ERROR_MESSAGE_LENGTH);
      onNotice({ severity: "error", message: msg });
      enqueueSnackbar(msg, { variant: "error" });
      return;
    }

    if (code && state) {
      exchangeOAuthMutateAsync({ code, state, callback_url: callbackUrl })
        .then(() => {
          if (!isMountedRef.current) return;
          const msg = "Connected account OAuth sign-in completed.";
          onNotice({ severity: "success", message: msg });
          enqueueSnackbar(msg, { variant: "success" });
        })
        .catch((err) => {
          if (!isMountedRef.current) return;
          const msg = extractPoolError(
            err,
            "Could not complete OAuth sign-in. Please try again.",
          );
          onNotice({ severity: "error", message: msg });
          enqueueSnackbar(msg, { variant: "error" });
        });
    }
  }, [
    callbackUrl,
    clearCallbackParams,
    exchangeOAuthMutateAsync,
    onNotice,
    queryClient,
    searchString,
  ]);
}

function RouterOAuthCallbackBridge({ onNotice }) {
  const location = useLocation();
  const [, setSearchParams] = useSearchParams();
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const callbackUrl = `${origin}${location.pathname}${location.search}${location.hash}`;

  const clearCallbackParams = useCallback(() => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        OAUTH_CALLBACK_PARAMS.forEach((key) => next.delete(key));
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  useOAuthCallbackLanding({
    searchString: location.search,
    callbackUrl,
    clearCallbackParams,
    onNotice,
  });

  return null;
}

RouterOAuthCallbackBridge.propTypes = {
  onNotice: PropTypes.func.isRequired,
};

function WindowOAuthCallbackBridge({ onNotice }) {
  const searchString =
    typeof window !== "undefined" ? window.location.search || "" : "";
  const callbackUrl = typeof window !== "undefined" ? window.location.href : "";

  const clearCallbackParams = useCallback(() => {
    if (typeof window === "undefined") return;
    const cleaned = new URLSearchParams(window.location.search || "");
    OAUTH_CALLBACK_PARAMS.forEach((key) => cleaned.delete(key));
    const nextSearch = cleaned.toString();
    const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash || ""}`;
    try {
      window.history.replaceState({}, "", nextUrl);
    } catch {
      // ignore history errors in restricted frames
    }
  }, []);

  useOAuthCallbackLanding({
    searchString,
    callbackUrl,
    clearCallbackParams,
    onNotice,
  });

  return null;
}

WindowOAuthCallbackBridge.propTypes = {
  onNotice: PropTypes.func.isRequired,
};

export default function AccountPoolsPanel({
  canEdit = true,
  hideHeader = false,
  onViewUsage,
}) {
  const mobile = useMediaQuery("(max-width:639.95px)");
  const [addOpen, setAddOpen] = useState(false);
  const [connectPrefill, setConnectPrefill] = useState({
    provider: null,
    label: "",
    scope: null,
  });
  const [clientDialogOpen, setClientDialogOpen] = useState(false);
  const [busyIds, setBusyIds] = useState(() => new Set());
  // Accounts whose last Refresh failed: their row offers Reconnect while the
  // token is expired.
  const [refreshFailedIds, setRefreshFailedIds] = useState(() => new Set());
  const [removeTarget, setRemoveTarget] = useState(null);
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

  const authContext = useContext(AuthContext);
  const currentUserId =
    authContext?.user?.id != null ? String(authContext.user.id) : "";
  const { policy: sharingPolicy, setCodexSharing } = useAccountPoolPolicy();
  const poolsQuery = useAccountPools();
  // silent: a gateway refusal of the model list must not sign the user out.
  const modelsQuery = useAccountPoolModels({
    enabled: POOL_MODELS_ROUTES_AVAILABLE,
    silent: true,
  });
  const updateAccount = useUpdatePoolAccount();
  const deleteAccount = useDeletePoolAccount();
  const inRouter = useInRouterContext();
  const updatePolicy = useUpdatePoolPolicy();
  const [savedPolicy, setSavedPolicy] = useState({});
  const refreshOAuth = useRefreshPoolOAuth();
  const refreshModels = useRefreshPoolModels();
  const [oauthNotice, setOauthNotice] = useState(null);

  // The server refuses a Viewer every write here, their own account included.
  const readOnly = useGatewayReadOnly();
  const canMutateAccount = (account) => {
    if (readOnly) return false;
    const isWorkspace =
      account?.scope === "workspace_pool" || account?.scope === "workspace";
    const isOwner =
      !currentUserId ||
      !account?.owner_user_id ||
      String(account.owner_user_id) === currentUserId;
    return isWorkspace ? canEdit : isOwner;
  };

  const payload = poolsQuery.data;
  const accounts = useMemo(
    () =>
      (Array.isArray(payload?.accounts) ? payload.accounts : []).filter(
        (acc) => {
          const authType = String(acc?.auth_type || "").toLowerCase();
          return (
            !authType ||
            authType === "oauth" ||
            authType === "oauth2" ||
            authType === "oidc"
          );
        },
      ),
    [payload],
  );
  const health = payload?.health;
  const policyKnown = Boolean(payload?.policy);
  const policyTooltip = payload && !policyKnown ? POOL_POLICY_AWAY_TOOLTIP : "";
  // While the gateway is away: the saved choice as read when the page opened,
  // with what was saved here since.
  const policy = payload?.policy ?? { ...sharingPolicy, ...savedPolicy };
  const oauthClientConfigs = payload?.oauth_client_configs;
  const models = modelsQuery.data?.models;

  const rawStrategy =
    policy?.strategy ||
    health?.default_strategy ||
    accounts[0]?.strategy ||
    "cache_sticky_balanced";
  const strategy = normalizeStrategy(rawStrategy);
  const strategyOptions = balancingOptionsFor(strategy);
  const fallbackToByok = policy?.fallback_to_byok ?? true;

  // Only users who can manage at least one account get the control; the gateway
  // refreshes only accounts the caller may mutate (CanMutate) and reports that outcome.
  const canRefreshModels = useMemo(
    () =>
      !readOnly &&
      accounts.some((acc) =>
        canManagePoolAccount(acc, { userId: currentUserId, isAdmin: canEdit }),
      ),
    [accounts, currentUserId, canEdit, readOnly],
  );

  const handleRefreshModels = async () => {
    try {
      const res = await refreshModels.mutateAsync();
      const providers = new Set(
        accounts.map((acc) => acc?.provider).filter(Boolean),
      );
      const { message, variant } = refreshModelsToast(res, {
        fallbackProviderCount: providers.size,
        hasVisibleAccounts: accounts.length > 0,
      });
      enqueueSnackbar(message, { variant });
    } catch (err) {
      enqueueSnackbar(extractPoolError(err, "Could not refresh models"), {
        variant: "error",
      });
    }
  };

  const countsByProvider = useMemo(() => {
    const map = {};
    for (const acc of accounts) {
      const key = normalizeProviderKey(acc.provider);
      map[key] = (map[key] || 0) + 1;
    }
    return map;
  }, [accounts]);

  const groupedAccounts = useMemo(() => {
    const byProvider = new Map();
    for (const acc of accounts) {
      const key = normalizeProviderKey(acc.provider);
      if (!byProvider.has(key)) byProvider.set(key, []);
      byProvider.get(key).push(acc);
    }

    const orderIndex = new Map(
      OAUTH_SUBSCRIPTION_PROVIDERS.map((p, idx) => [p.id, idx]),
    );

    return Array.from(byProvider.entries())
      .sort(([a], [b]) => {
        const ia = orderIndex.has(a) ? orderIndex.get(a) : 999;
        const ib = orderIndex.has(b) ? orderIndex.get(b) : 999;
        return ia - ib || a.localeCompare(b);
      })
      .map(([providerId, list]) => {
        const meta = oauthProviderMetaFor(providerId);
        const brand = providerBrandFor(providerId);
        return {
          id: providerId,
          name: meta?.name || brand?.label || providerId,
          accounts: list,
        };
      });
  }, [accounts]);

  const openConnectModal = (providerId = null, prefill = {}) => {
    setConnectPrefill({
      provider: providerId,
      label: typeof prefill.label === "string" ? prefill.label : "",
      scope: typeof prefill.scope === "string" ? prefill.scope : null,
    });
    setAddOpen(true);
  };

  const isBusy = (id) => busyIds.has(id);

  const run = async (id, fn, okMessage) => {
    setBusyIds((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
    try {
      await fn();
      if (okMessage) enqueueSnackbar(okMessage, { variant: "success" });
    } catch (err) {
      enqueueSnackbar(extractPoolError(err), { variant: "error" });
    } finally {
      setBusyIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
    }
  };

  const handleRefreshOAuth = (account) =>
    run(
      account.id,
      async () => {
        try {
          await refreshOAuth.mutateAsync(account.id);
          setRefreshFailedIds((prev) => {
            const next = new Set(prev);
            next.delete(account.id);
            return next;
          });
        } catch (err) {
          setRefreshFailedIds((prev) => new Set(prev).add(account.id));
          throw err;
        }
      },
      `Refreshed OAuth token for ${account.label || account.provider}`,
    );

  const handleReconnect = (account) => {
    openConnectModal(normalizeProviderKey(account.provider), {
      label: account.label || "",
      scope: account.scope || "personal",
    });
  };

  const handleToggleScope = (account) =>
    run(
      account.id,
      () =>
        updateAccount.mutateAsync({
          id: account.id,
          patch: {
            scope:
              account.scope === "workspace_pool"
                ? "personal"
                : "workspace_pool",
          },
        }),
      "Subscription scope updated",
    );

  const handleTogglePause = (account) => {
    const nextPaused = !(account.paused || account.status === "paused");
    return run(
      account.id,
      () =>
        updateAccount.mutateAsync({
          id: account.id,
          patch: { paused: nextPaused },
        }),
      nextPaused ? "Subscription paused" : "Subscription resumed",
    );
  };

  const openLimits = (acc) => {
    setLimitsFor(acc);
    setLimits({
      daily_token_cap: acc?.daily_token_cap ? String(acc.daily_token_cap) : "",
      monthly_usd_cap: acc?.monthly_usd_cap ? String(acc.monthly_usd_cap) : "",
    });
  };

  const handleSaveLimits = () => {
    if (!limitsFor) return undefined;
    const target = limitsFor;
    return run(
      target.id,
      async () => {
        await updateAccount.mutateAsync({
          id: target.id,
          patch: {
            daily_token_cap: Number(limits.daily_token_cap) || 0,
            monthly_usd_cap: Number(limits.monthly_usd_cap) || 0,
          },
        });
        setLimitsFor(null);
      },
      "Limits updated",
    );
  };

  const handleRemove = (account) => {
    setRemoveTarget(account);
  };

  const confirmRemove = async () => {
    if (!removeTarget) return;
    const target = removeTarget;
    setRemoveTarget(null);
    await run(
      target.id,
      () => deleteAccount.mutateAsync(target.id),
      "Subscription disconnected and OAuth tokens revoked",
    );
  };

  const handlePolicyPatch = (patch, msg) =>
    run(
      "policy",
      async () => {
        await updatePolicy.mutateAsync(patch);
        setSavedPolicy((prev) => ({ ...prev, ...patch }));
      },
      msg,
    );

  return (
    <Stack spacing={3} data-testid="account-pools-panel">
      {!hideHeader && (
        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "stretch", sm: "center" }}
          spacing={1.25}
        >
          <Stack spacing={0.5}>
            <Typography component="div" variant="m1" fontWeight={600}>
              OAuth Subscriptions
            </Typography>
            <Typography component="div" variant="s1" color="text.secondary">
              Pool your team&apos;s OAuth AI subscriptions with automatic
              prompt-cache affinity and rate-limit failover.
            </Typography>
          </Stack>
        </Stack>
      )}

      {poolsQuery.isError && (
        <Alert
          severity="warning"
          action={
            <Button
              variant="outlined"
              color="inherit"
              onClick={() => poolsQuery.refetch()}
            >
              Try again
            </Button>
          }
        >
          {extractPoolError(
            poolsQuery.error,
            "Connected OAuth subscriptions could not be loaded.",
          )}
        </Alert>
      )}

      {/* One-Line Pool Policy & Safety-Net Bar */}
      <Box
        data-testid="pool-policy-bar"
        sx={{
          px: 1.75,
          py: 1.25,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction={{ xs: "column", lg: "row" }}
          alignItems={{ xs: "flex-start", lg: "center" }}
          justifyContent="space-between"
          spacing={1.5}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            spacing={1.5}
            flexWrap="wrap"
            useFlexGap
          >
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography variant="s3" color="text.secondary" fontWeight={500}>
                Balancing
              </Typography>
              <Tooltip title={policyTooltip}>
                <Box component="span" sx={{ display: "inline-flex" }}>
                  <Select
                    size="small"
                    value={strategy}
                    disabled={!policyKnown || !canEdit || isBusy("policy")}
                    onChange={(e) => {
                      const next = e.target.value;
                      const match = strategyOptions.find((o) => o.id === next);
                      handlePolicyPatch(
                        { strategy: next },
                        `Balancing set to ${match?.label || next}`,
                      );
                    }}
                    inputProps={{
                      "aria-label": "Balancing strategy",
                      "data-testid": "pool-strategy-select",
                    }}
                    sx={{ minWidth: 200 }}
                  >
                    {strategyOptions.map((opt) => (
                      <MenuItem key={opt.id} value={opt.id}>
                        {opt.label}
                      </MenuItem>
                    ))}
                  </Select>
                </Box>
              </Tooltip>
            </Stack>

            <Tooltip title={policyTooltip}>
              <Box component="span" sx={{ display: "inline-flex" }}>
                <FormControlLabel
                  sx={{ m: 0 }}
                  control={
                    <Switch
                      size="small"
                      checked={Boolean(fallbackToByok)}
                      disabled={!policyKnown || !canEdit || isBusy("policy")}
                      onChange={(e) =>
                        handlePolicyPatch(
                          { fallback_to_byok: e.target.checked },
                          e.target.checked
                            ? "BYOK & Credits fallback enabled"
                            : "BYOK & Credits fallback disabled",
                        )
                      }
                      inputProps={{
                        "aria-label":
                          "Fall back to Providers (BYOK) / Credits when OAuth accounts hit rate limits",
                        "data-testid": "byok-fallback-toggle",
                      }}
                    />
                  }
                  label={
                    <Typography variant="s3" color="text.secondary">
                      Fall back to Providers (BYOK) / Credits when OAuth
                      accounts hit rate limits
                    </Typography>
                  }
                />
              </Box>
            </Tooltip>

            <FormControlLabel
              sx={{ m: 0 }}
              control={
                <Switch
                  size="small"
                  checked={
                    sharingPolicy?.allow_shared_codex_subscriptions === true
                  }
                  disabled={!canEdit || isBusy("policy")}
                  onChange={(e) =>
                    run(
                      "policy",
                      () => setCodexSharing(e.target.checked),
                      e.target.checked
                        ? "Codex workspace sharing enabled"
                        : "Codex workspace sharing disabled",
                    )
                  }
                  inputProps={{
                    "aria-label":
                      "Allow sharing one personal Codex (ChatGPT) subscription with the whole workspace",
                    "data-testid": "codex-sharing-toggle",
                  }}
                />
              }
              label={
                <Typography variant="s3" color="text.secondary">
                  Allow sharing one personal Codex (ChatGPT) subscription with
                  the whole workspace
                </Typography>
              }
            />
          </Stack>

          <Button
            size="small"
            variant="outlined"
            onClick={() => setClientDialogOpen(true)}
            startIcon={<Iconify icon="solar:code-square-linear" width={14} />}
            data-testid="use-in-clients-btn"
            sx={{ flexShrink: 0 }}
          >
            Use in CLI / IDE
          </Button>
        </Stack>
      </Box>

      {inRouter ? (
        <RouterOAuthCallbackBridge onNotice={setOauthNotice} />
      ) : (
        <WindowOAuthCallbackBridge onNotice={setOauthNotice} />
      )}

      {oauthNotice && (
        <Alert
          severity={oauthNotice.severity}
          onClose={() => setOauthNotice(null)}
          data-testid="oauth-callback-notice"
        >
          {oauthNotice.message}
        </Alert>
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

      {payload?.source === "persisted" && accounts.length > 0 && (
        <Alert severity="warning" data-testid="pool-saved-copy-notice">
          The gateway did not report these accounts. This is the saved list:
          their status and usage, the balancing method and the fallback are not
          known right now.
        </Alert>
      )}

      {/* Zone 1: Connected Subscriptions (Grouped by Provider, Multi-Account First) */}
      <Stack spacing={1.5} data-testid="connected-subscriptions-zone">
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography variant="m3" fontWeight={600}>
              Connected Subscriptions
            </Typography>
            <Chip
              size="small"
              label={accounts.length}
              variant="outlined"
              data-testid="connected-subscriptions-count"
            />
          </Stack>
          {canRefreshModels && (
            <Button
              size="small"
              variant="outlined"
              onClick={handleRefreshModels}
              disabled={refreshModels.isPending}
              data-testid="connected-accounts-refresh-models-btn"
            >
              {refreshModels.isPending ? "Refreshing..." : "Refresh Models"}
            </Button>
          )}
        </Stack>

        {poolsQuery.isLoading ? (
          <Skeleton variant="rounded" height={140} />
        ) : groupedAccounts.length === 0 ? (
          <Box
            data-testid="pool-empty-state"
            sx={{
              p: 3,
              textAlign: "center",
              borderRadius: "8px",
              border: "1px dashed",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Typography
              component="div"
              variant="m3"
              fontWeight={600}
              sx={{ mb: 0.75 }}
            >
              No OAuth subscriptions connected yet
            </Typography>
            <Typography component="div" variant="s1" color="text.secondary">
              Sign in with Claude, ChatGPT, Google Gemini, or GitHub Copilot
              below to pool subscriptions across your team.
            </Typography>
          </Box>
        ) : (
          <Stack spacing={2}>
            {groupedAccounts.map((group) => (
              <Box
                key={group.id}
                data-testid={`pool-provider-group-${group.id}`}
                sx={{
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  overflow: "hidden",
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                  sx={{
                    px: 1.75,
                    py: 1.25,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Stack direction="row" alignItems="center" spacing={1.25}>
                    <Box
                      sx={{
                        width: 28,
                        height: 28,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: "divider",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        bgcolor: "background.default",
                        flexShrink: 0,
                      }}
                    >
                      <ProviderLogo providerId={group.id} />
                    </Box>
                    <Typography variant="s1" fontWeight={600}>
                      {group.name}
                    </Typography>
                    <Chip
                      size="small"
                      variant="outlined"
                      label={`${group.accounts.length} ${group.accounts.length === 1 ? "account" : "accounts"}`}
                    />
                  </Stack>

                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => openConnectModal(group.id)}
                    disabled={readOnly}
                    data-testid={`pool-group-add-${group.id}`}
                  >
                    + Add another
                  </Button>
                </Stack>

                {mobile ? (
                  <Stack spacing={1} sx={{ p: 1.25 }}>
                    {group.accounts.map((account) => (
                      <AccountPoolRow
                        key={account.id}
                        mobile
                        account={account}
                        busy={isBusy(account.id)}
                        refreshFailed={refreshFailedIds.has(account.id)}
                        canMutate={canMutateAccount(account)}
                        canToggleScope={canEdit}
                        onToggleScope={handleToggleScope}
                        onTogglePause={handleTogglePause}
                        onRemove={handleRemove}
                        onViewUsage={onViewUsage}
                        onEditLimits={openLimits}
                        onRefreshOAuth={handleRefreshOAuth}
                        onReconnect={handleReconnect}
                      />
                    ))}
                  </Stack>
                ) : (
                  <Box sx={{ overflowX: "auto" }}>
                    <Table size="small">
                      <TableHead>
                        <TableRow>
                          <TableCell>Account</TableCell>
                          <TableCell>Scope</TableCell>
                          <TableCell>Status</TableCell>
                          <TableCell>Cache &amp; Quota</TableCell>
                          <TableCell align="right">Actions</TableCell>
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {group.accounts.map((account) => (
                          <AccountPoolRow
                            key={account.id}
                            account={account}
                            busy={isBusy(account.id)}
                            refreshFailed={refreshFailedIds.has(account.id)}
                            canMutate={canMutateAccount(account)}
                            canToggleScope={canEdit}
                            onToggleScope={handleToggleScope}
                            onTogglePause={handleTogglePause}
                            onRemove={handleRemove}
                            onViewUsage={onViewUsage}
                            onEditLimits={openLimits}
                            onRefreshOAuth={handleRefreshOAuth}
                            onReconnect={handleReconnect}
                          />
                        ))}
                      </TableBody>
                    </Table>
                  </Box>
                )}
              </Box>
            ))}
          </Stack>
        )}
      </Stack>

      {/* Zone 2: Connect a Subscription (2 Calm OAuth-Only Tiers) */}
      <Stack spacing={2} data-testid="connect-subscription-zone">
        <Stack spacing={0.5}>
          <Typography component="div" variant="m3" fontWeight={600}>
            Connect a Subscription
          </Typography>
          <Typography component="div" variant="s3" color="text.secondary">
            Sign in with official OAuth2 to pool personal or team subscriptions
            with zero API key management.
          </Typography>
          {readOnly && (
            <Typography component="div" variant="s2" color="text.secondary">
              {GATEWAY_VIEWER_ACCOUNTS_REASON}
            </Typography>
          )}
        </Stack>

        {/* Tier 1: Featured 1-Click OAuth cards (4-col responsive grid) */}
        <Box
          data-testid="featured-oauth-grid"
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr",
              sm: "repeat(2, minmax(0, 1fr))",
              lg: "repeat(4, minmax(0, 1fr))",
            },
            gap: 1.5,
          }}
        >
          {FEATURED_OAUTH_PROVIDERS.map((prov) => {
            const count = countsByProvider[prov.id] || 0;
            return (
              <Box
                key={prov.id}
                data-testid={`featured-oauth-card-${prov.id}`}
                sx={{
                  p: 1.75,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  display: "flex",
                  flexDirection: "column",
                  justifyContent: "space-between",
                  gap: 1.5,
                  minWidth: 0,
                }}
              >
                <Stack spacing={1}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                  >
                    <Box
                      sx={{
                        width: 34,
                        height: 34,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: "divider",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        bgcolor: "background.default",
                        flexShrink: 0,
                      }}
                    >
                      <ProviderLogo providerId={prov.id} />
                    </Box>
                    {count > 0 && (
                      <Chip
                        size="small"
                        color="primary"
                        variant="outlined"
                        label={`${count} connected`}
                      />
                    )}
                  </Stack>
                  <Box>
                    <Typography variant="s1" fontWeight={600} noWrap>
                      {prov.name}
                    </Typography>
                    <Typography
                      variant="s3"
                      color="text.secondary"
                      sx={{ display: "block", mt: 0.25 }}
                    >
                      {prov.subtitle}
                    </Typography>
                  </Box>
                </Stack>

                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  fullWidth
                  onClick={() => openConnectModal(prov.id)}
                  disabled={readOnly}
                  data-testid={`featured-oauth-btn-${prov.id}`}
                >
                  {prov.oauthCta}
                </Button>
              </Box>
            );
          })}
        </Box>

        {/* Tier 2: More OAuth / OIDC Subscriptions */}
        <Stack spacing={1} data-testid="more-oauth-grid">
          <Typography variant="s3" color="text.secondary" fontWeight={500}>
            More OAuth / OIDC Subscriptions
          </Typography>
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(3, minmax(0, 1fr))",
              },
              gap: 1,
            }}
          >
            {MORE_OAUTH_PROVIDERS.map((prov) => {
              const count = countsByProvider[prov.id] || 0;
              return (
                <Stack
                  key={prov.id}
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1.25}
                  data-testid={`more-oauth-item-${prov.id}`}
                  sx={{
                    px: 1.5,
                    py: 1.25,
                    borderRadius: "8px",
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.paper",
                    minWidth: 0,
                  }}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    sx={{ minWidth: 0 }}
                  >
                    <Box
                      sx={{
                        width: 28,
                        height: 28,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: "divider",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        bgcolor: "background.default",
                        flexShrink: 0,
                      }}
                    >
                      <ProviderLogo providerId={prov.id} />
                    </Box>
                    <Box sx={{ minWidth: 0 }}>
                      <Typography variant="s1" fontWeight={500} noWrap>
                        {prov.name}
                      </Typography>
                      {count > 0 && (
                        <Typography
                          variant="s3"
                          color="text.secondary"
                          sx={{ display: "block" }}
                        >
                          {count} connected
                        </Typography>
                      )}
                    </Box>
                  </Stack>

                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => openConnectModal(prov.id)}
                    disabled={readOnly}
                    data-testid={`more-oauth-btn-${prov.id}`}
                    sx={{ flexShrink: 0 }}
                  >
                    Connect via OAuth
                  </Button>
                </Stack>
              );
            })}
          </Box>
        </Stack>
      </Stack>

      <AddPoolAccountDialog
        open={addOpen}
        onClose={() => {
          setAddOpen(false);
          setConnectPrefill({ provider: null, label: "", scope: null });
        }}
        canEdit={canEdit}
        oauthClientConfigs={oauthClientConfigs}
        initialProvider={connectPrefill.provider}
        initialLabel={connectPrefill.label}
        initialScope={connectPrefill.scope}
        defaultStrategy={
          KNOWN_STRATEGIES.has(strategy) ? strategy : "cache_sticky_balanced"
        }
      />

      <ClientConnectDialog
        open={clientDialogOpen}
        onClose={() => setClientDialogOpen(false)}
        health={health}
        models={models}
      />

      <ClosableDialog
        open={Boolean(limitsFor)}
        onClose={() => setLimitsFor(null)}
        fullWidth
        maxWidth="xs"
        data-testid="pool-limits-dialog"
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
          <Button
            variant="contained"
            color="primary"
            onClick={handleSaveLimits}
          >
            Save limits
          </Button>
        </DialogActions>
      </ClosableDialog>

      <ConfirmDialog
        open={Boolean(removeTarget)}
        onClose={() => setRemoveTarget(null)}
        title="Disconnect subscription"
        content={
          removeTarget
            ? `Disconnect "${removeTarget.label || removeTarget.provider}"? Stored OAuth tokens will be permanently revoked.`
            : ""
        }
        action={
          <Button
            variant="contained"
            color="error"
            onClick={confirmRemove}
            data-testid="confirm-remove-account-btn"
          >
            Disconnect
          </Button>
        }
      />
    </Stack>
  );
}

AccountPoolsPanel.propTypes = {
  canEdit: PropTypes.bool,
  hideHeader: PropTypes.bool,
  onViewUsage: PropTypes.func,
};
