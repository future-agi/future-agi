import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import {
  HEALTH_CHECK_TIMEOUT_MESSAGE,
  HEALTH_CHECK_TIMEOUT_MS,
  healthCheckFailureReason,
} from "../hooks/useGatewayHealthCheck";
import {
  CREDITS_ROUTE,
  creditsOnFromStatus,
  noUsableModelSentence,
} from "src/components/custom-model-dropdown/noUsableModel";

import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayPageFrame,
} from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import {
  useGatewayConfig,
  useProviderHealth,
} from "../providers/hooks/useGatewayConfig";
import { buildProviderRows } from "../providers/provider-rows";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import {
  useManagedCatalog,
  useManagedModelsStatus,
} from "../models/hooks/useManagedModels";
import { modelPath } from "../models/modelLinks";
import GettingStarted from "../onboarding/GettingStarted";
import { resolveGatewayRequestCounter } from "../onboarding/requestCounter";
import { setupReadiness } from "../onboarding/setupReadiness";
import { useRequestCount } from "../onboarding/useRequestCount";
import {
  CopyButton,
  Figure,
  GatewayHealthChip,
  SettingsPanel,
} from "../settings/ui";
import { isPermissionError } from "../settings/useSettingsWriteAccess";
import CostTotal from "../components/CostTotal";
import { overviewCost, val } from "../utils/analyticsHelpers";
import {
  BASE_URL_UNAVAILABLE,
  PLACEHOLDER_REQUEST_NOTE,
} from "../utils/snippetBaseUrl";
import {
  DERIVED_ENDPOINT_NOTE,
  REPORTED_ENDPOINT_NOTE,
  gatewayEndpoint,
} from "../utils/gatewayEndpoint";
import GatewayQuickAccess from "./GatewayQuickAccess";
import QuickstartCode from "./QuickstartCode";
import GatewaySnippetKey from "./GatewaySnippetKey";
import {
  configuredRouteCandidates,
  creditRouteCandidates,
  discoverySnippets,
  quickstartSnippets,
} from "./quickstart";
import { GATEWAY_MONO } from "../utils/fonts";

const gw = paths.dashboard.gateway;

// The Overview's panels take the gateway tiles' radius (the Quick access
// row's), a step tighter than the settings pages' panel.
const PANEL_SX = { borderRadius: 1.5 };

// The platform's health check of the gateway (views/gateway.py list and
// health_check): "healthy" when the gateway answered, else "unreachable".
const HEALTHY = new Set(["healthy", "connected"]);

// What a failed health check says. health_check answers 400 with result
// {status: "unreachable", error} when the gateway does not answer, and
// src/utils/axios rejects with that body. Only a reason safe to show is named.
function healthCheckFailure(err) {
  const result = err?.result;
  const reason = healthCheckFailureReason(err);
  if (result?.status === "unreachable") {
    return reason ? `Gateway unreachable: ${reason}` : "Gateway unreachable";
  }
  return reason ? `Health check failed: ${reason}` : "Health check failed";
}

const CHECK_TIP =
  "Check that the platform can reach the gateway. Providers are listed as configured, not called.";

function providerList(data) {
  const providers = data?.providers;
  if (Array.isArray(providers)) return providers;
  if (providers && typeof providers === "object") {
    return Object.entries(providers).map(([name, info]) => ({
      name,
      ...(typeof info === "object" ? info : {}),
    }));
  }
  return [];
}

const num = (value) => (value == null || value === "" ? null : Number(value));

// The Providers page's rows (providers/provider-rows.js), so both pages agree:
// the gateway config lists the providers (else the org config, else the
// providers read itself), the 24 h numbers are merged in by id, and a provider
// with no requests shows no latency or error rate.
function overviewProviderRows(config, orgConfig, providerData, providers) {
  const listed =
    config?.providers || orgConfig?.providers
      ? config
      : {
          providers: Object.fromEntries(
            providers.map((provider) => [
              provider.id || provider.name,
              provider,
            ]),
          ),
        };
  return buildProviderRows(listed, orgConfig, providerData).map((row) => ({
    id: row.id,
    name: row.displayName,
    models: row.models,
    modelCount: row.models.length,
    requests: row.requests,
    errorRate: row.errorRate,
    latency: row.avgLatencyMs,
  }));
}

// Providers with their real 24 h numbers (request count, error rate and
// latency come from the request logs). No health colour: the gateway sets
// "healthy" only through a breaker that is off in every shipped config, so
// a provider's health is not something the console can read.
const PROVIDER_COLUMNS = [
  { field: "name", headerName: "Provider", minWidth: 200, flex: 1.6 },
  {
    field: "modelCount",
    headerName: "Models",
    minWidth: 90,
    flex: 0.6,
    tooltipValueGetter: ({ data }) => (data?.models || []).join(", ") || null,
  },
  {
    field: "requests",
    headerName: "Requests (24h)",
    minWidth: 130,
    flex: 0.9,
    valueFormatter: ({ value }) =>
      value == null ? "—" : Number(value).toLocaleString(),
  },
  {
    field: "errorRate",
    headerName: "Error rate (24h)",
    minWidth: 130,
    flex: 0.9,
    valueFormatter: ({ value }) =>
      value == null ? "—" : `${Number(value).toFixed(1)}%`,
  },
  {
    field: "latency",
    headerName: "Avg latency (24h)",
    minWidth: 140,
    flex: 0.9,
    valueFormatter: ({ value }) =>
      value == null ? "—" : `${Math.round(Number(value))} ms`,
  },
];

function OverviewSkeleton() {
  return (
    <Stack spacing={2} data-testid="overview-loading">
      <Skeleton variant="rounded" height={260} />
      <Skeleton variant="rounded" height={120} />
      <Skeleton variant="rounded" height={160} />
    </Stack>
  );
}

// The error rate is judged against 5% only once the period has requests: "0%"
// over no requests is not healthy, and a rate the API did not give is not
// judged either (dev 4a1c6e93df).
const ERROR_RATE_LIMIT = 5;

function errorRateHint(requests, errorRate) {
  if (!requests || errorRate == null) return null;
  return errorRate > ERROR_RATE_LIMIT
    ? { text: "Above 5%", color: "status.danger.fg" }
    : { text: "Under 5%", color: "status.success.fg" };
}

// Each figure opens the Analytics view it sums up.
const KPI_ANALYTICS = {
  requests: gw.analytics,
  cost: `${gw.analytics}/cost`,
  latency: `${gw.analytics}/latency`,
  errors: `${gw.analytics}/errors`,
  cache: `${gw.providers}?tab=cache`,
};

function KpiLink({ href, children }) {
  return (
    <Link
      component={RouterLink}
      href={href}
      color="inherit"
      underline="hover"
      sx={{ display: "block", minWidth: 0 }}
    >
      {children}
    </Link>
  );
}

KpiLink.propTypes = {
  href: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
};

function Kpis({ overview }) {
  const requests = num(val(overview?.total_requests));
  const latency = num(val(overview?.avg_latency_ms));
  const errorRate = num(val(overview?.error_rate));
  const cacheHitRate = num(val(overview?.cache_hit_rate));
  const cacheHits = num(val(overview?.cache_hits));
  const errorHint = errorRateHint(requests, errorRate);
  return (
    <Box
      data-testid="overview-kpis"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "1fr 1fr",
          md: "repeat(3, minmax(0, 1fr))",
          lg: "repeat(5, minmax(0, 1fr))",
        },
        gap: 2,
      }}
    >
      <KpiLink href={KPI_ANALYTICS.requests}>
        <Figure
          label="Requests"
          value={requests == null ? "—" : requests.toLocaleString()}
        />
      </KpiLink>
      <KpiLink href={KPI_ANALYTICS.cost}>
        <Figure
          label="Cost"
          value={overview ? <CostTotal {...overviewCost(overview)} /> : "—"}
        />
      </KpiLink>
      <KpiLink href={KPI_ANALYTICS.latency}>
        <Figure
          label="Avg latency"
          value={
            latency == null || !requests ? "—" : `${Math.round(latency)} ms`
          }
        />
      </KpiLink>
      <KpiLink href={KPI_ANALYTICS.errors}>
        <Figure
          label="Error rate"
          value={
            errorRate == null || !requests ? "—" : `${errorRate.toFixed(1)}%`
          }
          caption={
            errorHint && (
              <Box component="span" sx={{ color: errorHint.color }}>
                {errorHint.text}
              </Box>
            )
          }
        />
      </KpiLink>
      <KpiLink href={KPI_ANALYTICS.cache}>
        <Figure
          label="Cache hit rate"
          value={
            cacheHitRate == null || !requests
              ? "—"
              : `${cacheHitRate.toFixed(1)}%`
          }
          caption={
            cacheHits != null && cacheHits > 0
              ? `${cacheHits.toLocaleString()} cached`
              : undefined
          }
        />
      </KpiLink>
    </Box>
  );
}

Kpis.propTypes = { overview: PropTypes.object };

const readFailed = (query) => Boolean(query.isError || query.error);
const readPending = (query) => Boolean(query.isLoading || query.isPending);
const currentData = (query) =>
  readFailed(query) || readPending(query) ? undefined : query.data;

function ReadPanel({ query, label, children }) {
  if (readFailed(query)) {
    return (
      <Alert
        severity="warning"
        action={
          <Button
            color="inherit"
            size="small"
            disabled={query.isFetching}
            onClick={() => query.refetch?.()}
          >
            {query.isFetching ? "Trying again…" : "Try again"}
          </Button>
        }
      >
        Could not load {label}
      </Alert>
    );
  }
  if (readPending(query)) {
    return (
      <Skeleton aria-label={`Loading ${label}`} variant="rounded" height={64} />
    );
  }
  return children;
}
ReadPanel.propTypes = {
  query: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

function creditGuidance(status, readiness) {
  if (readiness === "ready")
    return "Future AGI credits are available for eligible catalog models.";
  if (status?.available === false)
    return "Credit-funded models are not available on this deployment.";
  if (status?.enabled === false)
    return "Credit-funded models are turned off for this organization.";
  if (readiness === "not-ready")
    return "No usable credits are available. You can use your own provider account instead.";
  return "Credit availability has not been confirmed. Your own provider account is a separate setup path.";
}

// The AI Gateway's home: endpoint setup stays usable when another read fails.
export default function GatewayOverviewPage() {
  const navigate = useNavigate();
  const {
    gateway,
    gatewayId,
    isLoading,
    error,
    refreshGateways,
    hosted,
    deploymentModeConfirmed,
    retryDeploymentMode,
  } = useGatewayContext();
  const providerQuery = useProviderHealth(gatewayId);
  // Optional config reads only enrich the provider grid. They never establish
  // whether a provider was pushed or complete source readiness.
  const configQuery = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const keysQuery = useApiKeys(gatewayId);
  const orgQuery = useOrgConfig();
  const requestQuery = useRequestCount({ enabled: Boolean(gatewayId) });
  const managedStatus = useManagedModelsStatus();
  const providerData = currentData(providerQuery);
  const gatewayConfig = currentData(configQuery);
  const orgConfig = currentData(orgQuery);
  const readiness = setupReadiness({
    providers: providerData?.providers,
    keys: currentData(keysQuery),
    managedStatus: currentData(managedStatus),
  });
  const managedOffered = readiness.managed === "ready";
  // The catalog is read only once credits are ready: its chat models are
  // request targets for an organization without an own-key provider.
  const catalogQuery = useManagedCatalog({ enabled: managedOffered });
  const catalogModels = managedOffered
    ? currentData(catalogQuery)?.models
    : undefined;
  const [selectedModel, setSelectedModel] = useState(null);
  const [recipe, setRecipe] = useState("request");

  // Check health posts to the gateway: Owner or Admin only, as on Gateway
  // settings (useGatewayAdmin). Anyone else sees it disabled, with the role
  // it needs.
  const { canEdit } = useGatewayAdmin();
  const healthCheck = useMutation({
    mutationFn: async (id) => {
      const { data } = await axios.post(
        endpoints.gateway.healthCheck(id),
        {},
        { timeout: HEALTH_CHECK_TIMEOUT_MS },
      );
      return data;
    },
    // Reported here; the app-wide mutation handler adds no second toast.
    meta: { errorHandled: true },
    onSuccess: (data) => {
      refreshGateways?.();
      const status = data?.result?.status;
      enqueueSnackbar(
        status === "healthy" ? "Gateway healthy" : "Health check complete",
        { variant: status === "healthy" ? "success" : "info" },
      );
    },
    onError: (err) => {
      refreshGateways?.();
      // No answer within the timeout is not proof the gateway is down.
      if (
        err?.transportCode === "ECONNABORTED" ||
        err?.code === "ECONNABORTED"
      ) {
        enqueueSnackbar(HEALTH_CHECK_TIMEOUT_MESSAGE, { variant: "warning" });
        return;
      }
      // A 401 or 403 is a refusal, not the gateway failing to answer: said
      // as Gateway settings says it, without the server's text.
      enqueueSnackbar(
        isPermissionError(err)
          ? "Health check not authorized"
          : healthCheckFailure(err),
        { variant: "error" },
      );
    },
  });

  // The last 24 hours, fixed for this visit. No gateway_id: the overview
  // contract has none, and the dev request guard refuses unknown params.
  const range = useMemo(() => {
    const end = new Date();
    const start = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    return { start: start.toISOString(), end: end.toISOString() };
  }, []);
  const metricsQuery = useAnalyticsOverview(range, {
    enabled: Boolean(gatewayId),
  });
  const requestCounter = useMemo(
    () =>
      resolveGatewayRequestCounter({
        logCount:
          typeof requestQuery.data === "number" ? requestQuery.data : null,
        overviewTotalRequests: val(metricsQuery.data?.total_requests),
        overviewErrorCount: val(metricsQuery.data?.error_count),
        overviewErrorRate: val(metricsQuery.data?.error_rate),
        providerData,
        apiKeys: currentData(keysQuery),
        logging: gatewayConfig?.logging,
        storageMode: gatewayConfig?.gateway_log_storage_mode,
      }),
    [
      requestQuery.data,
      metricsQuery.data,
      providerData,
      keysQuery,
      gatewayConfig?.logging,
      gatewayConfig?.gateway_log_storage_mode,
    ],
  );

  const stacked = useCardLayout();
  const providers = useMemo(() => providerList(providerData), [providerData]);
  const providerRows = useMemo(
    () =>
      overviewProviderRows(gatewayConfig, orgConfig, providerData, providers),
    [gatewayConfig, orgConfig, providerData, providers],
  );
  const ownCandidates = useMemo(
    () => configuredRouteCandidates(providers),
    [providers],
  );
  const creditCandidates = useMemo(
    () => creditRouteCandidates(catalogModels),
    [catalogModels],
  );
  // Own-key routes first; a catalog id an own provider also serves is listed once.
  const candidates = useMemo(() => {
    const own = new Set(ownCandidates.map((candidate) => candidate.id));
    return [
      ...ownCandidates,
      ...creditCandidates.filter((candidate) => !own.has(candidate.id)),
    ];
  }, [ownCandidates, creditCandidates]);
  const creditOnly = ownCandidates.length === 0 && creditCandidates.length > 0;
  // Only a measured-healthy provider gets an automatic selection. Cold-start
  // and credit users explicitly choose an example; their choice stays local.
  const choice =
    selectedModel === null
      ? candidates.find((candidate) => candidate.health === "healthy")
      : candidates.find((candidate) => candidate.id === selectedModel);
  const model = choice?.id;
  // The quickstart's base URL, and the Endpoint row's (Settings > General
  // shows the same): the confirmed public URL when a reader could call it,
  // else on a confirmed self-hosted gateway the address this browser reaches
  // it at (this page's host name and the gateway's published port) or its
  // reported address, each said to be so, otherwise the marked placeholder
  // with a note (utils/gatewayEndpoint.js).
  const quickstart = gatewayEndpoint(gateway?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const quickstartUrl = quickstart.url;
  const snippets = useMemo(() => {
    if (!quickstartUrl) return [];
    if (recipe === "discover") return discoverySnippets(quickstartUrl);
    return model ? quickstartSnippets(quickstartUrl, model) : [];
  }, [quickstartUrl, model, recipe]);
  const tryModelHref = model ? modelPath(model, "try") : null;
  // Try a model opens the model's Try it tab, so it is offered only where the
  // gateway says it serves Try it. Elsewhere it is disabled beside what works
  // instead, the model menus' sentence: a gateway API key on Future AGI
  // credits when they are on, else the organization's own provider key.
  const tryItAvailable = gateway?.delegatedPlaygroundAvailable === true;
  const tryItUnavailableReason = noUsableModelSentence(
    creditsOnFromStatus(currentData(managedStatus))
      ? CREDITS_ROUTE.API_KEY
      : CREDITS_ROUTE.NONE,
  );
  const checkSetup = () =>
    Promise.allSettled(
      [providerQuery, keysQuery, managedStatus, requestQuery].map((query) =>
        query.refetch?.(),
      ),
    );

  const frame = (content) => (
    <GatewayPageFrame
      title="Overview"
      documentTitle="AI Gateway"
      description="Your AI Gateway: the endpoint to call, and the last 24 hours."
      actions={
        <Button
          variant="outlined"
          href="https://docs.futureagi.com/docs/command-center"
          target="_blank"
          rel="noopener noreferrer"
        >
          Docs
        </Button>
      }
    >
      {content}
    </GatewayPageFrame>
  );

  if (isLoading) return frame(<OverviewSkeleton />);

  if (error || !gateway) {
    return frame(
      <GatewayEmptyState
        icon="gateway"
        title="Couldn't reach the AI Gateway"
        description={
          error?.message ||
          "No gateway answered for this organization. It may still be starting."
        }
        actionLabel="Try again"
        onAction={refreshGateways}
      />,
    );
  }

  // The Endpoint row is the address to send requests to: the confirmed public
  // address, or a self-hosted gateway's reported one, else the placeholder
  // labelled as an example, with its note below. Never an unconfirmed
  // deployment's address.
  const endpointConfigured = quickstart.configured;
  const endpointUrl = quickstart.url;
  // The not-reachable warning shows where the platform has an address to
  // check: the confirmed public one on a hosted deployment, the reported one
  // on a confirmed self-hosted one.
  const checkedAddress = deploymentModeConfirmed
    ? hosted
      ? endpointConfigured
        ? quickstartUrl
        : ""
      : gateway.baseUrl || ""
    : "";
  const healthy = HEALTHY.has(gateway.status);
  const checkButton = (label) => (
    <GatewayAdminOnly allowed={canEdit}>
      <Button
        size="small"
        color="inherit"
        onClick={() => healthCheck.mutate(gatewayId)}
        disabled={!canEdit || !gatewayId || healthCheck.isPending}
      >
        {healthCheck.isPending ? "Checking…" : label}
      </Button>
    </GatewayAdminOnly>
  );

  return frame(
    <>
      <GatewayQuickAccess />

      <RequestLoggingOffBanner
        logging={gatewayConfig?.logging}
        storageMode={gatewayConfig?.gateway_log_storage_mode}
        logCount={requestCounter.logCount}
        gatewayRequestCount={requestCounter.observedSuccessfulCount}
        hasKeyActivity={requestCounter.hasKeyActivity}
        logsNotArriving={requestCounter.logsNotArriving}
      />

      {!healthy && checkedAddress && (
        <Alert severity="warning" action={checkButton("Check health")}>
          The gateway is not reachable from the platform: its last health check
          reported {gateway.status || "no status"}.
        </Alert>
      )}

      <SettingsPanel
        title="Endpoint"
        // On the placeholder the note below says why and what to do; the
        // description does not say it again.
        description={
          endpointConfigured
            ? "Send OpenAI-compatible requests here with one of your API keys."
            : undefined
        }
        testId="overview-endpoint"
        sx={PANEL_SX}
        actions={
          <Stack direction="row" alignItems="center" gap={1}>
            <GatewayHealthChip
              status={
                !endpointConfigured && healthy ? "degraded" : gateway.status
              }
            />
            {healthy &&
              (canEdit ? (
                <Tooltip title={CHECK_TIP} arrow>
                  <span>{checkButton("Check health")}</span>
                </Tooltip>
              ) : (
                checkButton("Check health")
              ))}
          </Stack>
        }
      >
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{ minWidth: 0 }}
        >
          {!endpointConfigured && (
            <Typography typography="s2" color="text.secondary">
              Example:
            </Typography>
          )}
          <Box
            component="code"
            sx={{
              fontFamily: GATEWAY_MONO,
              typography: "m3",
              overflowWrap: "anywhere",
              minWidth: 0,
            }}
          >
            {endpointUrl}
          </Box>
          {endpointConfigured && (
            <CopyButton text={endpointUrl} label="Copy endpoint" />
          )}
        </Stack>
        {quickstart.asReported && (
          <Typography typography="s3" color="text.secondary">
            {REPORTED_ENDPOINT_NOTE}
          </Typography>
        )}
        {quickstart.derived && (
          <Typography typography="s3" color="text.secondary">
            {DERIVED_ENDPOINT_NOTE}
          </Typography>
        )}
        {!endpointConfigured && (
          <Alert
            severity="info"
            action={
              !deploymentModeConfirmed && retryDeploymentMode ? (
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => retryDeploymentMode()}
                >
                  Try deployment mode again
                </Button>
              ) : undefined
            }
          >
            {/* A confirmed self-hosted deployment with no public address gets
                the new-key dialog's note: nothing is missing from the
                console. */}
            {quickstart.kind === "placeholder"
              ? PLACEHOLDER_REQUEST_NOTE
              : BASE_URL_UNAVAILABLE}
            {deploymentModeConfirmed && hosted && (
              <>
                {" "}
                Ask your deployment administrator to set
                AGENTCC_GATEWAY_PUBLIC_URL.
              </>
            )}
          </Alert>
        )}
        {quickstartUrl ? (
          <Stack spacing={2} sx={{ minWidth: 0 }}>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ maxWidth: "80ch" }}
            >
              Your gateway API key authenticates your application. A provider
              key connects your provider account; requests through it are billed
              by that provider. Do not put a provider key in these examples.
            </Typography>
            <Stack
              direction="row"
              gap={1}
              sx={{ flexWrap: "wrap" }}
              aria-label="Request recipes"
            >
              <Button
                size="small"
                variant="outlined"
                sx={{
                  bgcolor: recipe === "request" ? "action.selected" : undefined,
                }}
                color={recipe === "request" ? "primary" : "inherit"}
                aria-pressed={recipe === "request"}
                onClick={() => setRecipe("request")}
              >
                First request
              </Button>
              <Button
                size="small"
                variant="outlined"
                sx={{
                  bgcolor:
                    recipe === "discover" ? "action.selected" : undefined,
                }}
                color={recipe === "discover" ? "primary" : "inherit"}
                aria-pressed={recipe === "discover"}
                onClick={() => setRecipe("discover")}
              >
                Discover models
              </Button>
            </Stack>
            {recipe === "request" && (
              <>
                {candidates.length > 0 && (
                  <TextField
                    select
                    fullWidth
                    size="small"
                    label="Configured model"
                    value={model || ""}
                    onChange={(event) => setSelectedModel(event.target.value)}
                    SelectProps={{ native: true }}
                    InputLabelProps={{ shrink: true }}
                  >
                    <option value="">Choose a model</option>
                    {candidates.map((candidate) => (
                      <option key={candidate.id} value={candidate.id}>
                        {candidate.id} — {candidate.healthLabel}
                      </option>
                    ))}
                  </TextField>
                )}
                {choice ? (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    role="status"
                  >
                    {choice.billing === "managed"
                      ? "Runs on Future AGI credits; each request uses your credit balance."
                      : choice.health === "healthy"
                        ? "Provider measured healthy over recent requests; this is not a model compatibility test."
                        : `${choice.healthLabel}; health is unmeasured.`}{" "}
                    {choice.compatibility === "unverified"
                      ? "Chat-shaped example; compatibility is unverified. Check the model's API requirements before running."
                      : "Chat support is reported by the model metadata; this example has not been tested."}
                  </Typography>
                ) : (
                  <Stack spacing={1}>
                    <Typography typography="s2" color="text.secondary">
                      {readFailed(providerQuery) || readPending(providerQuery)
                        ? "Configured models could not be confirmed yet. Try the Providers panel below again, or discover models with your gateway key."
                        : candidates.length
                          ? creditOnly
                            ? "Choose a credit-eligible model to prepare a chat-shaped example on Future AGI credits. Selecting and copying do not send a request."
                            : "Choose a configured model to prepare a chat-shaped example. Selecting and copying do not send a request."
                          : managedOffered
                            ? readPending(catalogQuery)
                              ? "Loading credit-eligible models…"
                              : "Credit-eligible models could not be listed. Browse models for API examples, or add and apply a provider."
                            : "No usable configured model is selected. Add and apply a provider, or browse models for API examples."}
                    </Typography>
                    <Stack direction="row" gap={2} sx={{ flexWrap: "wrap" }}>
                      <Link
                        component={RouterLink}
                        href={gw.providers}
                        typography="s2"
                      >
                        Manage providers
                      </Link>
                      <Link
                        component={RouterLink}
                        href={gw.models}
                        typography="s2"
                      >
                        Browse models
                      </Link>
                    </Stack>
                  </Stack>
                )}
              </>
            )}
            {recipe === "discover" && (
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ maxWidth: "80ch" }}
              >
                List models with your gateway API key. Copy an exact returned
                model ID, not its display name. The models visible to your key
                can differ from the catalog. An auto entry does not guarantee
                eligible routing candidates. Copying this recipe does not send a
                request.
              </Typography>
            )}
            <GatewaySnippetKey
              gatewayId={gatewayId}
              route={recipe === "request" ? choice : null}
            >
              {(secret) =>
                snippets.length > 0 ? (
                  <QuickstartCode snippets={snippets} personalKey={secret} />
                ) : null
              }
            </GatewaySnippetKey>
          </Stack>
        ) : null}
        {quickstartUrl && (
          <Typography typography="s2" color="text.secondary">
            Set{" "}
            <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
              AGENTCC_API_KEY
            </Box>{" "}
            to one of your API keys.{" "}
            <Link
              component={RouterLink}
              href={`${gw.keys}?create=1`}
              underline="hover"
            >
              Create a key
            </Link>
          </Typography>
        )}
      </SettingsPanel>

      <ReadPanel query={managedStatus} label="credit availability">
        <Stack spacing={0.5}>
          <Typography typography="s2" color="text.secondary">
            {creditGuidance(currentData(managedStatus), readiness.managed)}
          </Typography>
          {managedOffered && (
            <Link
              component={RouterLink}
              href={gw.models}
              typography="s2"
              underline="hover"
            >
              Browse credit-eligible models
            </Link>
          )}
        </Stack>
      </ReadPanel>

      <GettingStarted
        readiness={readiness}
        requestQuery={requestQuery}
        gatewaySuccessfulRequestCount={requestCounter.observedSuccessfulCount}
        loggingOff={requestCounter.loggingOff}
        onCheckAgain={checkSetup}
        canRunConsole={canEdit}
        tryModelHref={tryModelHref || undefined}
        tryItAvailable={tryItAvailable}
        tryItUnavailableReason={tryItUnavailableReason}
      />

      <SettingsPanel
        title="Last 24 hours"
        description={
          requestCounter.loggingOff &&
          (requestCounter.observedRequestCount > 0 ||
            requestCounter.hasKeyActivity)
            ? "Request logging is off; counts below reflect live gateway counters."
            : "Every request through this gateway, from the request logs."
        }
        sx={PANEL_SX}
        actions={
          <Stack direction="row" spacing={2} alignItems="center">
            {(requestCounter.effectiveRequestCount > 0 ||
              requestCounter.hasKeyActivity) && (
              <Typography
                typography="s3"
                color="text.secondary"
                data-testid="gateway-request-counter"
              >
                {requestCounter.effectiveRequestCount > 0
                  ? `${requestCounter.effectiveRequestCount.toLocaleString()} ${requestCounter.effectiveRequestCount === 1 ? "request" : "requests"} observed`
                  : "API key activity detected"}
              </Typography>
            )}
            <Link
              component={RouterLink}
              href={gw.analytics}
              typography="s2"
              underline="hover"
            >
              Open analytics
            </Link>
          </Stack>
        }
      >
        <ReadPanel query={metricsQuery} label="metrics">
          {metricsQuery.data ? (
            <Kpis overview={metricsQuery.data} />
          ) : (
            <Typography typography="s2" color="text.secondary">
              Metrics have not been reported.
            </Typography>
          )}
        </ReadPanel>
      </SettingsPanel>

      <SettingsPanel
        title="Providers"
        description="Where the gateway sends requests for your own keys. Live errors are in Monitoring."
        sx={PANEL_SX}
        actions={
          <Stack direction="row" gap={2}>
            <Link
              component={RouterLink}
              href={gw.monitoring}
              typography="s2"
              underline="hover"
            >
              Monitoring
            </Link>
            <Link
              component={RouterLink}
              href={gw.providers}
              typography="s2"
              underline="hover"
            >
              Manage providers
            </Link>
          </Stack>
        }
      >
        <ReadPanel query={providerQuery} label="providers">
          {providerData?.providers ? (
            stacked && providerRows.length > 0 ? (
              <StackedRowCards
                aria-label="Providers"
                rows={providerRows}
                getId={(row) => String(row.id)}
                renderTitle={(row) => row.name}
                renderMeta={(row) => [
                  `${row.modelCount ?? 0} models · ${
                    row.requests == null
                      ? "—"
                      : Number(row.requests).toLocaleString()
                  } requests (24h)`,
                  `Error rate ${
                    row.errorRate == null
                      ? "—"
                      : `${Number(row.errorRate).toFixed(1)}%`
                  } · Avg latency ${
                    row.latency == null
                      ? "—"
                      : `${Math.round(Number(row.latency))} ms`
                  }`,
                ]}
              />
            ) : (
              <GatewayGrid
                rowData={providerRows}
                columnDefs={PROVIDER_COLUMNS}
                stateKey="gateway-overview-providers"
                getRowId={(params) => String(params.data.id)}
                height={Math.max(providerRows.length, 1) * 40 + 42}
                tooltipShowDelay={300}
                emptyState={{
                  icon: "providers",
                  title: "No providers yet",
                  description: managedOffered
                    ? "Add your own provider keys, or use managed models from the catalog."
                    : "Add your own provider keys; the gateway routes requests through them.",
                  actionLabel: "Add a provider",
                  onAction: () => navigate(gw.providers),
                }}
              />
            )
          ) : (
            <Typography typography="s2" color="text.secondary">
              Provider configuration has not been reported.
            </Typography>
          )}
        </ReadPanel>
      </SettingsPanel>
    </>,
  );
}
