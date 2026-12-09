import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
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
import Tabs from "@mui/material/Tabs";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { alpha, useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import AccountPoolHealthStrip from "./AccountPoolHealthStrip";
import AccountPoolRow from "./AccountPoolRow";
import AddPoolAccountDialog from "./AddPoolAccountDialog";
import ConnectedAccountTestDialog from "./ConnectedAccountTestDialog";
import {
  OFFICIAL_16_PROVIDERS,
  providerBrandAccent,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import {
  extractPoolError,
  useAccountPoolModels,
  useAccountPools,
  useDeletePoolAccount,
  useRefreshPoolModels,
  useRefreshPoolOAuth,
  useUpdatePoolAccount,
  useUpdatePoolPolicy,
} from "./hooks/useAccountPools";
import {
  modelsForAccount,
  normalizeConnectedModels,
} from "./hooks/useConnectedAccountModels";

const CONNECTION_TABS = [
  { id: "all", label: "All Connections" },
  { id: "oauth", label: "OAuth Subscriptions" },
  { id: "api_key", label: "API Keys" },
];

const FILTERS = [
  { id: "all", label: "All" },
  { id: "workspace_pool", label: "Team Shared" },
  { id: "personal", label: "Personal" },
  { id: "active", label: "Active" },
  { id: "cooling", label: "Cooling" },
];

const STRATEGIES = [
  {
    id: "oauth_first_api_fallback",
    label: "OAuth First → API Key Overflow",
    badge: "Recommended",
    desc: "Routes through OAuth subscriptions with cache affinity first, overflowing to API keys on 429 or soft caps.",
  },
  {
    id: "cache_sticky_balanced",
    label: "Cache-Sticky Balanced",
    desc: "Keeps repeat prompts on the same account for KV cache hits, rebalancing above soft cap.",
  },
  {
    id: "least_utilized",
    label: "Least Utilized",
    desc: "Routes each request to the account with the most RPM/TPM headroom.",
  },
  {
    id: "round_robin",
    label: "Round Robin",
    desc: "Distributes requests evenly across connected accounts by weight.",
  },
  {
    id: "priority_fallback",
    label: "Priority Failover",
    desc: "Uses primary accounts first and fails over on 429 or soft caps.",
  },
];

function isOAuthAccount(account) {
  return account?.auth_type === "oauth2" || account?.auth_type === "oauth";
}

function matchesConnectionTab(account, tab) {
  if (tab === "oauth") return isOAuthAccount(account);
  if (tab === "api_key") return !isOAuthAccount(account);
  return true;
}

function matchesFilter(account, filter) {
  switch (filter) {
    case "workspace_pool":
    case "personal":
      return account.scope === filter;
    case "active":
      return account.status === "active";
    case "cooling":
      return account.status === "cooling";
    default:
      return true;
  }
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
      variant="caption"
      fontWeight={600}
      sx={{
        color:
          providerBrandAccent(brand, theme.palette.mode) || "primary.main",
        fontSize: 11,
      }}
    >
      {(brand?.initials || providerId.slice(0, 2)).toUpperCase()}
    </Typography>
  );
}
ProviderLogo.propTypes = { providerId: PropTypes.string.isRequired };

function ClientConnectDialog({ open, onClose, health, models }) {
  const [clientTab, setClientTab] = useState("claude");
  const origin =
    typeof window !== "undefined" ? window.location.origin : "http://127.0.0.1:8090";
  const gatewayUrl = origin.includes(":4300")
    ? origin.replace(":4300", ":8090")
    : `${origin}/v1`;
  const baseV1 = gatewayUrl.endsWith("/v1") ? gatewayUrl : `${gatewayUrl}/v1`;

  const snippets = {
    claude: `export ANTHROPIC_BASE_URL="${gatewayUrl.replace(/\/v1$/, "")}"\nexport ANTHROPIC_AUTH_TOKEN="<your-gateway-key>"\nclaude`,
    codex: `export OPENAI_BASE_URL="${baseV1}"\nexport OPENAI_API_KEY="<your-gateway-key>"\ncodex`,
    cursor: `OpenAI API Base URL: ${baseV1}\nAPI Key: <your-gateway-key>\n# Works in Cursor Settings → Models & Windsurf Custom Provider`,
    omega: `# Omega Console is auto-connected!\n# All ${health?.total_accounts ?? 0} connected accounts & ${models?.length ?? health?.models_available ?? 0} models are immediately available in Omega Agents & Playground.`,
  };

  const handleCopy = (text) => {
    navigator.clipboard?.writeText(text);
    enqueueSnackbar("Configuration copied to clipboard", { variant: "success" });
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
        <Typography component="span" variant="h6" fontWeight={600} sx={{ display: "block" }}>
          Use in Claude Code, Codex, Cursor & Omega
        </Typography>
        <Typography component="span" variant="body2" color="text.secondary" sx={{ display: "block" }}>
          Point your IDE or CLI at the AI Gateway to share connected accounts, prompt-cache affinity, and 429 failover.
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

          <Tabs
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
          </Tabs>

          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.75,
              borderRadius: "8px",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.default",
              fontFamily: "monospace",
              fontSize: 12.5,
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

export default function AccountPoolsPanel({
  canEdit = true,
  hideHeader = false,
  onViewUsage,
}) {
  const theme = useTheme();
  const mobile = useMediaQuery("(max-width:639.95px)");
  const [connectionTab, setConnectionTab] = useState("all");
  const [filter, setFilter] = useState("all");
  const [addOpen, setAddOpen] = useState(false);
  const [selectedProvider, setSelectedProvider] = useState(null);
  const [selectedAuthTab, setSelectedAuthTab] = useState(null);
  const [clientDialogOpen, setClientDialogOpen] = useState(false);
  const [busyId, setBusyId] = useState(null);
  // { account } pins a test to one account; { provider } tests its pool.
  const [testTarget, setTestTarget] = useState(null);

  const poolsQuery = useAccountPools();
  const modelsQuery = useAccountPoolModels();
  const updateAccount = useUpdatePoolAccount();
  const deleteAccount = useDeletePoolAccount();
  const updatePolicy = useUpdatePoolPolicy();
  const refreshModels = useRefreshPoolModels();
  const refreshOAuth = useRefreshPoolOAuth();

  const payload = poolsQuery.data;
  const accounts = useMemo(
    () => (Array.isArray(payload?.accounts) ? payload.accounts : []),
    [payload],
  );
  const health = payload?.health;
  const policy = payload?.policy;
  const oauthProviders = payload?.oauth_providers;
  const oauthClientConfigs = payload?.oauth_client_configs;
  const models = modelsQuery.data?.models;

  const strategy =
    policy?.strategy ||
    health?.default_strategy ||
    accounts[0]?.strategy ||
    "cache_sticky_balanced";
  const managedCaching =
    policy?.managed_prompt_caching ?? health?.managed_prompt_caching ?? true;
  const softCap = Math.round(
    policy?.soft_balance_cap_pct ?? health?.soft_balance_cap_pct ?? 80,
  );

  const countsByProvider = useMemo(() => {
    const map = {};
    for (const a of accounts) {
      const key = String(a.provider || "").toLowerCase();
      if (!map[key]) map[key] = { total: 0, oauth: 0, apiKey: 0 };
      map[key].total += 1;
      if (isOAuthAccount(a)) map[key].oauth += 1;
      else map[key].apiKey += 1;
    }
    return map;
  }, [accounts]);

  const connectionCounts = useMemo(() => {
    let oauth = 0;
    let apiKey = 0;
    for (const a of accounts) {
      if (isOAuthAccount(a)) oauth += 1;
      else apiKey += 1;
    }
    return { all: accounts.length, oauth, api_key: apiKey };
  }, [accounts]);

  const pooledModels = useMemo(
    () =>
      normalizeConnectedModels(
        modelsQuery.data,
        accounts.filter((a) => !a.paused),
        strategy,
      ),
    [modelsQuery.data, accounts, strategy],
  );

  const testModels = useMemo(() => {
    if (testTarget?.account) return modelsForAccount(testTarget.account, strategy);
    if (testTarget?.provider) {
      return pooledModels.filter((m) => m.provider === testTarget.provider);
    }
    return [];
  }, [testTarget, pooledModels, strategy]);

  const handleTestAccount = (account) => setTestTarget({ account });

  const visible = useMemo(
    () =>
      accounts.filter(
        (a) => matchesConnectionTab(a, connectionTab) && matchesFilter(a, filter),
      ),
    [accounts, connectionTab, filter],
  );

  const openConnectModal = (providerId = null, authTab = null) => {
    setSelectedProvider(providerId);
    setSelectedAuthTab(authTab);
    setAddOpen(true);
  };

  const handleRefreshOAuth = (account) =>
    run(
      account.id,
      () => refreshOAuth.mutateAsync(account.id),
      `Refreshed OAuth token for ${account.label}`,
    );

  const handleReconnect = (account) => {
    openConnectModal(account.provider, "oauth2");
  };

  const run = async (id, fn, okMessage) => {
    setBusyId(id);
    try {
      await fn();
      if (okMessage) enqueueSnackbar(okMessage, { variant: "success" });
    } catch (err) {
      enqueueSnackbar(extractPoolError(err), { variant: "error" });
    } finally {
      setBusyId(null);
    }
  };

  const handleToggleScope = (account) =>
    run(
      account.id,
      () =>
        updateAccount.mutateAsync({
          id: account.id,
          patch: {
            scope:
              account.scope === "workspace_pool" ? "personal" : "workspace_pool",
          },
        }),
      "Account scope updated",
    );

  const handleTogglePause = (account) =>
    run(
      account.id,
      () =>
        updateAccount.mutateAsync({
          id: account.id,
          patch: { paused: !account.paused },
        }),
      account.paused ? "Account resumed" : "Account paused",
    );

  const handleRemove = (account) =>
    run(
      account.id,
      () => deleteAccount.mutateAsync(account.id),
      "Account removed and credentials zeroed",
    );

  const handlePolicyPatch = (patch, msg) =>
    run("policy", () => updatePolicy.mutateAsync(patch), msg);

  const handleRefreshModels = () =>
    run(
      "refresh-models",
      async () => {
        const res = await refreshModels.mutateAsync();
        enqueueSnackbar(
          `Synced ${res?.model_count ?? 0} models across ${res?.provider_count ?? 16} providers`,
          { variant: "success" },
        );
      },
      null,
    );

  return (
    <Stack spacing={2.5} data-testid="account-pools-panel">
      {/* Action Bar */}
      <Stack
        direction={{ xs: "column", sm: "row" }}
        justifyContent="space-between"
        alignItems={{ xs: "stretch", sm: "center" }}
        spacing={1.25}
      >
        {!hideHeader ? (
          <Box>
            <Typography variant="subtitle1" fontWeight={600}>
              Connected Accounts
            </Typography>
            <Typography variant="body2" color="text.secondary">
              Connect and balance your team&apos;s AI accounts with automatic prompt-cache affinity and rate-limit failover.
            </Typography>
          </Box>
        ) : (
          <Box />
        )}
        <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
          <Button
            size="small"
            variant="outlined"
            onClick={() => setClientDialogOpen(true)}
            data-testid="use-in-clients-btn"
          >
            Use in Claude Code / Codex / Cursor
          </Button>
          <Button
            size="small"
            variant="outlined"
            disabled={busyId === "refresh-models" || refreshModels.isPending}
            onClick={handleRefreshModels}
            data-testid="refresh-pool-models-btn"
          >
            {refreshModels.isPending ? "Syncing..." : "Refresh Models"}
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canEdit}
            onClick={() => openConnectModal(null)}
            data-testid="add-pool-account-btn"
          >
            + Connect Account
          </Button>
        </Stack>
      </Stack>

      {poolsQuery.isError && (
        <Alert
          severity="warning"
          action={
            <Button color="inherit" onClick={() => poolsQuery.refetch()}>
              Try again
            </Button>
          }
        >
          {extractPoolError(
            poolsQuery.error,
            "Connected accounts could not be loaded.",
          )}
        </Alert>
      )}

      {/* 1. Calm Overview Strip (4 KPIs) */}
      <AccountPoolHealthStrip health={health} models={models} />

      {/* 2. Interactive Balancing & Managed Prompt Caching Card */}
      <Box
        data-testid="balancing-policy-card"
        sx={{
          p: 2,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack spacing={1.75}>
          <Stack
            direction={{ xs: "column", md: "row" }}
            justifyContent="space-between"
            alignItems={{ xs: "flex-start", md: "center" }}
            spacing={1.25}
          >
            <Box>
              <Typography variant="subtitle2" fontWeight={600}>
                Load Balancing & Managed Prompt Caching
              </Typography>
              <Typography variant="caption" color="text.secondary">
                Preserve per-account KV/prompt cache affinity while preventing hotspotting across teammates.
              </Typography>
            </Box>
            <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap" useFlexGap>
              <FormControlLabel
                sx={{ m: 0 }}
                control={
                  <Switch
                    size="small"
                    checked={Boolean(managedCaching)}
                    disabled={!canEdit || busyId === "policy"}
                    onChange={(e) =>
                      handlePolicyPatch(
                        { managed_prompt_caching: e.target.checked },
                        e.target.checked
                          ? "Managed prompt caching enabled"
                          : "Managed prompt caching paused",
                      )
                    }
                    inputProps={{
                      "aria-label": "Managed Prompt Caching",
                      "data-testid": "managed-prompt-caching-toggle",
                    }}
                  />
                }
                label={
                  <Typography variant="caption" fontWeight={600}>
                    Managed Prompt Caching
                  </Typography>
                }
              />
              <Stack direction="row" spacing={0.75} alignItems="center">
                <Typography variant="caption" color="text.secondary">
                  Soft Cap
                </Typography>
                <Select
                  size="small"
                  value={softCap}
                  disabled={!canEdit || busyId === "policy"}
                  onChange={(e) =>
                    handlePolicyPatch(
                      { soft_balance_cap_pct: Number(e.target.value) },
                      `Soft balance cap set to ${e.target.value}%`,
                    )
                  }
                  inputProps={{
                    "aria-label": "Soft balance cap",
                    "data-testid": "soft-balance-cap-select",
                  }}
                  sx={{ height: 28, fontSize: 12, minWidth: 74 }}
                >
                  {[70, 75, 80, 85, 90].map((v) => (
                    <MenuItem key={v} value={v}>
                      {v}%
                    </MenuItem>
                  ))}
                </Select>
              </Stack>
            </Stack>
          </Stack>

          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(5, minmax(0, 1fr))",
              },
              gap: 1.25,
            }}
          >
            {STRATEGIES.map((s) => {
              const selected = strategy === s.id;
              return (
                <Box
                  key={s.id}
                  role="button"
                  tabIndex={0}
                  data-testid={`strategy-option-${s.id}`}
                  aria-pressed={selected}
                  onClick={() =>
                    canEdit &&
                    busyId !== "policy" &&
                    handlePolicyPatch(
                      { strategy: s.id },
                      `Routing strategy set to ${s.label}`,
                    )
                  }
                  onKeyDown={(e) => {
                    if ((e.key === "Enter" || e.key === " ") && canEdit) {
                      e.preventDefault();
                      handlePolicyPatch(
                        { strategy: s.id },
                        `Routing strategy set to ${s.label}`,
                      );
                    }
                  }}
                  sx={{
                    p: 1.25,
                    borderRadius: "8px",
                    cursor: canEdit ? "pointer" : "default",
                    border: "1px solid",
                    borderColor: selected ? "primary.main" : "divider",
                    bgcolor: selected
                      ? alpha(theme.palette.primary.main, 0.06)
                      : "transparent",
                    transition: "border-color 120ms ease, background-color 120ms ease",
                  }}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={0.5}
                    sx={{ mb: 0.5 }}
                  >
                    <Typography variant="caption" fontWeight={600}>
                      {s.label}
                    </Typography>
                    {s.badge && (
                      <Chip
                        size="small"
                        label={s.badge}
                        color="primary"
                        variant={selected ? "filled" : "outlined"}
                      />
                    )}
                  </Stack>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ display: "block", lineHeight: 1.35 }}
                  >
                    {s.desc}
                  </Typography>
                </Box>
              );
            })}
          </Box>
        </Stack>
      </Box>

      {/* 3. Visual 16-Provider Quick-Connect Grid */}
      <Box data-testid="provider-quick-connect-grid">
        <Stack
          direction="row"
          alignItems="baseline"
          justifyContent="space-between"
          sx={{ mb: 1.25 }}
        >
          <Typography variant="subtitle2" fontWeight={600}>
            Quick Connect · 16 Official Providers
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Official OAuth2 & Org API Keys only
          </Typography>
        </Stack>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              sm: "repeat(4, minmax(0, 1fr))",
              lg: "repeat(4, minmax(0, 1fr))",
            },
            gap: 1.25,
          }}
        >
          {OFFICIAL_16_PROVIDERS.map((prov) => {
            const provCounts = countsByProvider[prov.id] || {
              total: 0,
              oauth: 0,
              apiKey: 0,
            };
            const count = provCounts.total;
            const breakdown =
              count > 0
                ? [
                    provCounts.oauth > 0 ? `${provCounts.oauth} OAuth` : null,
                    provCounts.apiKey > 0 ? `${provCounts.apiKey} Key` : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : prov.authBadge;
            return (
              <Box
                key={prov.id}
                role="button"
                tabIndex={0}
                data-testid={`quick-connect-provider-${prov.id}`}
                onClick={() => canEdit && openConnectModal(prov.id)}
                onKeyDown={(e) => {
                  if ((e.key === "Enter" || e.key === " ") && canEdit) {
                    e.preventDefault();
                    openConnectModal(prov.id);
                  }
                }}
                sx={{
                  p: 1.25,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: count > 0 ? "primary.main" : "divider",
                  bgcolor: "background.paper",
                  cursor: canEdit ? "pointer" : "default",
                  transition: "border-color 120ms ease, transform 120ms ease",
                  "&:hover": canEdit
                    ? { borderColor: "primary.main" }
                    : undefined,
                  minWidth: 0,
                }}
              >
                <Stack direction="row" spacing={1} alignItems="center">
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
                      bgcolor: "background.default",
                      flexShrink: 0,
                    }}
                  >
                    <ProviderLogo providerId={prov.id} />
                  </Box>
                  <Box sx={{ minWidth: 0, flex: 1 }}>
                    <Stack direction="row" alignItems="center" justifyContent="space-between" spacing={0.5}>
                      <Typography variant="caption" fontWeight={600} noWrap>
                        {prov.shortName}
                      </Typography>
                      {count > 0 && (
                        <Chip
                          size="small"
                          label={count}
                          color="primary"
                          sx={{ minWidth: 20 }}
                        />
                      )}
                    </Stack>
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: "block", fontSize: 11 }}
                      noWrap
                    >
                      {breakdown}
                    </Typography>
                  </Box>
                  {count > 0 && (
                    <Button
                      size="small"
                      variant="text"
                      data-testid={`pool-provider-test-btn-${prov.id}`}
                      aria-label={`Test ${prov.shortName} connected accounts`}
                      onClick={(e) => {
                        e.stopPropagation();
                        setTestTarget({ provider: prov.id });
                      }}
                      onKeyDown={(e) => e.stopPropagation()}
                      sx={{ minWidth: 0, px: 0.75, flexShrink: 0 }}
                    >
                      Test
                    </Button>
                  )}
                </Stack>
              </Box>
            );
          })}
        </Box>
      </Box>

      {/* 4. Per-Account Live Usage & Cache Table */}
      <Stack spacing={1.25}>
        <Tabs
          value={connectionTab}
          onChange={(_, v) => setConnectionTab(v)}
          data-testid="pool-connection-type-tabs"
          sx={{ borderBottom: 1, borderColor: "divider" }}
        >
          {CONNECTION_TABS.map((t) => (
            <Tab
              key={t.id}
              value={t.id}
              data-testid={`pool-connection-tab-${t.id}`}
              label={`${t.label} (${connectionCounts[t.id] ?? 0})`}
            />
          ))}
        </Tabs>

        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "flex-start", sm: "center" }}
          spacing={1}
        >
          <Typography variant="subtitle2" fontWeight={600}>
            Active Connections ({visible.length})
          </Typography>
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
            {FILTERS.map((f) => (
              <Chip
                key={f.id}
                clickable
                size="small"
                label={f.label}
                data-testid={`pool-filter-${f.id}`}
                color={filter === f.id ? "primary" : "default"}
                variant={filter === f.id ? "filled" : "outlined"}
                onClick={() => setFilter(f.id)}
              />
            ))}
          </Stack>
        </Stack>

        {poolsQuery.isLoading ? (
          <Skeleton variant="rounded" height={160} />
        ) : visible.length === 0 ? (
          <Box
            data-testid="pool-empty-state"
            sx={{
              p: 3.5,
              textAlign: "center",
              borderRadius: "8px",
              border: "1px dashed",
              borderColor: "divider",
            }}
          >
            <Typography variant="subtitle2" fontWeight={600}>
              {accounts.length === 0
                ? "No connected accounts yet"
                : "No accounts match this filter"}
            </Typography>
            <Typography variant="body2" color="text.secondary">
              {accounts.length === 0
                ? "Pick any of the 16 providers above to connect an official OAuth2 account or API key."
                : "Pick another filter to see more connected accounts."}
            </Typography>
          </Box>
        ) : mobile ? (
          <Stack spacing={1.25}>
            {visible.map((account) => (
              <AccountPoolRow
                key={account.id}
                mobile
                account={account}
                busy={busyId === account.id || !canEdit}
                onToggleScope={handleToggleScope}
                onTogglePause={handleTogglePause}
                onRemove={handleRemove}
                onTest={handleTestAccount}
                onViewUsage={onViewUsage}
                onRefreshOAuth={handleRefreshOAuth}
                onReconnect={handleReconnect}
              />
            ))}
          </Stack>
        ) : (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              overflowX: "auto",
            }}
          >
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Account</TableCell>
                  <TableCell>Scope</TableCell>
                  <TableCell>Balanced Load</TableCell>
                  <TableCell>Prompt Cache</TableCell>
                  <TableCell align="right">Actions</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {visible.map((account) => (
                  <AccountPoolRow
                    key={account.id}
                    account={account}
                    busy={busyId === account.id || !canEdit}
                    onToggleScope={handleToggleScope}
                    onTogglePause={handleTogglePause}
                    onRemove={handleRemove}
                    onTest={handleTestAccount}
                    onViewUsage={onViewUsage}
                    onRefreshOAuth={handleRefreshOAuth}
                    onReconnect={handleReconnect}
                  />
                ))}
              </TableBody>
            </Table>
          </Box>
        )}
      </Stack>

      <AddPoolAccountDialog
        open={addOpen}
        onClose={() => {
          setAddOpen(false);
          setSelectedProvider(null);
          setSelectedAuthTab(null);
        }}
        oauthProviders={oauthProviders}
        oauthClientConfigs={oauthClientConfigs}
        initialProvider={selectedProvider}
        initialAuthTab={selectedAuthTab}
        defaultStrategy={strategy}
      />

      <ConnectedAccountTestDialog
        open={Boolean(testTarget)}
        onClose={() => setTestTarget(null)}
        models={testModels}
        account={
          testTarget?.account
            ? { id: testTarget.account.id, label: testTarget.account.label }
            : undefined
        }
      />

      <ClientConnectDialog
        open={clientDialogOpen}
        onClose={() => setClientDialogOpen(false)}
        health={health}
        models={models}
      />
    </Stack>
  );
}

AccountPoolsPanel.propTypes = {
  canEdit: PropTypes.bool,
  hideHeader: PropTypes.bool,
  onViewUsage: PropTypes.func,
};
