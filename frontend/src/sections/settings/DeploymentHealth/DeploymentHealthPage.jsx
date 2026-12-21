import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  Link,
  Stack,
  Typography,
} from "@mui/material";

import { apiPath } from "src/api/contracts/api-surface";
import Section from "src/components/section";
import { useCapabilities } from "src/hooks/useCapabilities";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import {
  deriveAuthHealth,
  deriveClickHouseHealth,
  deriveCoreHealth,
  deriveGatewayHealth,
  summarizeOverallState,
} from "./healthStatus";

const HEALTH_CHECK_TIMEOUT_MS = 10_000;

const PAGE_SX = {
  width: "100%",
  maxWidth: 960,
  minWidth: 0,
  mx: "auto",
  px: { xs: 2, sm: 0 },
  pb: 4,
};

const STATUS_META = {
  healthy: { label: "Healthy", color: "success" },
  degraded: { label: "Degraded", color: "warning" },
  disabled: { label: "Disabled", color: "default" },
  unavailable: { label: "Unavailable", color: "error" },
  checking: { label: "Checking…", color: "default" },
  unknown: { label: "Unknown", color: "default" },
};

const MODE_LABELS = {
  oss: "Self-hosted (OSS)",
  ee: "Self-hosted (Enterprise)",
  cloud: "Future AGI Cloud",
};

function StatusChip({ state }) {
  const meta = STATUS_META[state] || STATUS_META.unknown;
  return (
    <Chip
      size="small"
      variant="outlined"
      color={meta.color}
      label={meta.label}
      data-testid={`health-status-${state}`}
    />
  );
}
StatusChip.propTypes = { state: PropTypes.string.isRequired };

function ServiceRow({ id, name, description, state, detail, action }) {
  return (
    <Box
      data-testid={`health-service-${id}`}
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", sm: "minmax(180px, 1.2fr) 2fr auto" },
        gap: 1.5,
        alignItems: "center",
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0, pt: 0.5 },
      }}
    >
      <Box>
        <Typography variant="subtitle2">{name}</Typography>
        <Typography variant="caption" color="text.secondary">
          {description}
        </Typography>
      </Box>
      <Typography variant="body2" color="text.secondary">
        {detail}
      </Typography>
      <Stack direction="row" spacing={1} alignItems="center">
        <StatusChip state={state} />
        {action}
      </Stack>
    </Box>
  );
}
ServiceRow.propTypes = {
  id: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  state: PropTypes.string.isRequired,
  detail: PropTypes.string.isRequired,
  action: PropTypes.node,
};

export default function DeploymentHealthPage() {
  const deployment = useDeploymentMode();
  const capabilities = useCapabilities({ staleTime: 30_000 });

  const coreQuery = useQuery({
    queryKey: ["deployment-health", "core"],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(apiPath("/health/"), {
        timeout: HEALTH_CHECK_TIMEOUT_MS,
        signal,
      });
      return data;
    },
    retry: false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });

  const authQuery = useQuery({
    queryKey: ["deployment-health", "auth"],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(apiPath("/health/auth/"), {
        timeout: HEALTH_CHECK_TIMEOUT_MS,
        signal,
      });
      return data;
    },
    retry: false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });

  const clickhouseQuery = useQuery({
    queryKey: ["deployment-health", "clickhouse"],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(apiPath("/api/health/clickhouse/"), {
        timeout: HEALTH_CHECK_TIMEOUT_MS,
        signal,
      });
      return data;
    },
    retry: false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });

  const gatewayQuery = useQuery({
    queryKey: ["deployment-health", "gateway"],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(endpoints.gateway.list, {
        timeout: HEALTH_CHECK_TIMEOUT_MS,
        signal,
      });
      return data;
    },
    retry: false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });

  const core = deriveCoreHealth(coreQuery);
  const auth = deriveAuthHealth(authQuery);
  const clickhouse = deriveClickHouseHealth(clickhouseQuery);
  const gateway = deriveGatewayHealth(gatewayQuery);

  const overall = summarizeOverallState([
    core.state,
    auth.state,
    clickhouse.state,
    gateway.state,
  ]);

  const isRefreshing =
    coreQuery.isFetching ||
    authQuery.isFetching ||
    clickhouseQuery.isFetching ||
    gatewayQuery.isFetching ||
    capabilities.isFetching;

  const handleRefresh = () => {
    coreQuery.refetch();
    authQuery.refetch();
    clickhouseQuery.refetch();
    gatewayQuery.refetch();
    capabilities.refetch();
  };

  const featureEntries = Object.entries(capabilities.data?.features || {});
  const enabledFeatures = featureEntries.filter(([, f]) => f?.allowed === true);
  const unavailableFeatures = featureEntries.filter(
    ([, f]) => f?.allowed === false,
  );

  return (
    <Stack data-testid="deployment-health-page" spacing={2.5} sx={PAGE_SX}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={2}
        justifyContent="space-between"
        alignItems={{ xs: "flex-start", sm: "center" }}
      >
        <Box>
          <Typography component="h1" variant="h5">
            Deployment health
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Live readiness of core platform services, AI Gateway, and enabled
            capabilities for this deployment.
          </Typography>
        </Box>
        <Button
          variant="outlined"
          color="inherit"
          onClick={handleRefresh}
          disabled={isRefreshing}
          data-testid="deployment-health-refresh"
        >
          {isRefreshing ? "Checking…" : "Refresh checks"}
        </Button>
      </Stack>

      {overall === "unavailable" && (
        <Alert severity="warning" data-testid="deployment-health-alert">
          One or more platform dependencies reported unavailable. Review the
          service checks below.
        </Alert>
      )}
      {overall === "degraded" && (
        <Alert severity="info" data-testid="deployment-health-alert">
          Core services are up, with one or more dependencies reporting degraded
          status.
        </Alert>
      )}

      <Section variant="panel" sx={{ p: { xs: 2, sm: 3 } }}>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={1.5}
        >
          <Typography component="h2" variant="h6">
            Services
          </Typography>
          <StatusChip state={overall} />
        </Stack>
        <ServiceRow
          id="core"
          name="Core API"
          description="Control plane HTTP server"
          state={core.state}
          detail={core.detail}
        />
        <ServiceRow
          id="auth"
          name="Authentication stack"
          description="Database, cache, and token signing"
          state={auth.state}
          detail={auth.detail}
        />
        <ServiceRow
          id="clickhouse"
          name="Analytics store"
          description="ClickHouse trace & metrics storage"
          state={clickhouse.state}
          detail={clickhouse.detail}
        />
        <ServiceRow
          id="gateway"
          name="AI Gateway"
          description="Model proxy and request logging node"
          state={gateway.state}
          detail={gateway.detail}
          action={
            <Link
              component={RouterLink}
              href={paths.dashboard.gateway.settings}
              variant="caption"
              underline="hover"
            >
              Gateway settings
            </Link>
          }
        />
      </Section>

      <Section variant="panel" sx={{ p: { xs: 2, sm: 3 } }}>
        <Typography component="h2" variant="h6" mb={1.5}>
          Deployment posture
        </Typography>
        <Box
          component="dl"
          sx={{
            m: 0,
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "minmax(180px, 1fr) 2fr" },
            rowGap: 1,
            columnGap: 2,
          }}
        >
          <Typography component="dt" variant="body2" color="text.secondary">
            Deployment mode
          </Typography>
          <Typography
            component="dd"
            variant="body2"
            sx={{ m: 0 }}
            data-testid="deployment-health-mode"
          >
            {MODE_LABELS[deployment.mode] || deployment.mode}
          </Typography>

          <Typography component="dt" variant="body2" color="text.secondary">
            License state
          </Typography>
          <Typography
            component="dd"
            variant="body2"
            sx={{ m: 0 }}
            data-testid="deployment-health-license"
          >
            {capabilities.isLoading
              ? "Checking…"
              : capabilities.data?.license_state || "Not reported"}
          </Typography>

          {deployment.hostUpdateStatus && (
            <>
              <Typography component="dt" variant="body2" color="text.secondary">
                Host updates
              </Typography>
              <Typography component="dd" variant="body2" sx={{ m: 0 }}>
                <Link
                  component={RouterLink}
                  href={paths.dashboard.settings.updates}
                  underline="hover"
                >
                  Open host update report
                </Link>
              </Typography>
            </>
          )}
        </Box>
      </Section>

      <Section variant="panel" sx={{ p: { xs: 2, sm: 3 } }}>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={1.5}
        >
          <Typography component="h2" variant="h6">
            Capabilities
          </Typography>
          {featureEntries.length > 0 && (
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="deployment-health-capability-summary"
            >
              {enabledFeatures.length} enabled · {unavailableFeatures.length}{" "}
              not enabled
            </Typography>
          )}
        </Stack>
        {capabilities.isLoading && (
          <Typography variant="body2" color="text.secondary">
            Reading deployment capabilities…
          </Typography>
        )}
        {capabilities.isError && (
          <Alert severity="warning">
            Could not read deployment capabilities. Click Refresh checks to try
            again.
          </Alert>
        )}
        {!capabilities.isLoading &&
          !capabilities.isError &&
          featureEntries.length === 0 && (
            <Typography variant="body2" color="text.secondary">
              No capability entries were reported for this deployment.
            </Typography>
          )}
        {featureEntries.length > 0 && (
          <Stack direction="row" flexWrap="wrap" gap={1}>
            {featureEntries.map(([id, feature]) => (
              <Chip
                key={id}
                size="small"
                variant="outlined"
                color={feature?.allowed ? "success" : "default"}
                label={`${feature?.display_name || id}: ${feature?.allowed ? "Enabled" : "Not enabled"}`}
              />
            ))}
          </Stack>
        )}
      </Section>
    </Stack>
  );
}
