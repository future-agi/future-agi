import React, { useState } from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  extractPoolError,
  POOL_MODELS_ROUTES_AVAILABLE,
  useAccountPoolModels,
  useAccountPools,
  useRefreshPoolModels,
} from "../../providers/hooks/useAccountPools";
import { refreshModelsToast } from "../../providers/refreshModelsToast";
import { formatChartTime } from "../../utils/timeZone";

// The model list itself carries no sync time: each account has its own, and
// the pool's health the last refresh of them all.
function latestSync(...times) {
  const known = times.map((time) => Date.parse(time)).filter(Number.isFinite);
  return known.length ? Math.max(...known) : null;
}

export default function ConnectedAccountModelsStrip() {
  const modelsQuery = useAccountPoolModels({
    enabled: POOL_MODELS_ROUTES_AVAILABLE,
  });
  const pooledModels = Array.isArray(modelsQuery.data?.models)
    ? modelsQuery.data.models
    : [];
  // Read only for the sync time, so not while there is no strip to show it.
  const poolsQuery = useAccountPools({
    enabled: pooledModels.length > 0,
    silent: true,
  });
  const refreshModels = useRefreshPoolModels();
  const [lastSyncedAt, setLastSyncedAt] = useState(null);

  const connectedProviderCount = new Set(
    pooledModels.map((m) => m?.provider).filter(Boolean),
  ).size;

  const handleRefresh = async () => {
    try {
      const res = await refreshModels.mutateAsync();
      if (res?.last_refreshed_at) {
        setLastSyncedAt(res.last_refreshed_at);
      }
      const { message, variant } = refreshModelsToast(res, {
        fallbackProviderCount: connectedProviderCount,
        hasVisibleAccounts: pooledModels.length > 0,
      });
      enqueueSnackbar(message, { variant });
    } catch (err) {
      enqueueSnackbar(extractPoolError(err, "Could not refresh models"), {
        variant: "error",
      });
    }
  };

  const accounts = Array.isArray(poolsQuery.data?.accounts)
    ? poolsQuery.data.accounts
    : [];
  const syncedAt = latestSync(
    lastSyncedAt,
    modelsQuery.data?.last_refreshed_at,
    poolsQuery.data?.health?.last_models_refresh_at,
    ...accounts.map((account) => account?.last_models_sync_at),
  );
  const formattedSync =
    syncedAt === null ? "Not synced yet" : formatChartTime(syncedAt);

  // Nothing to show until an account is connected; the Connected accounts
  // page is where that starts.
  if (!pooledModels.length) return null;

  return (
    <Box
      data-testid="connected-account-models-strip"
      sx={{
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Stack spacing={1.25}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1}
        >
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <Typography variant="m3">Models via connected accounts</Typography>
            <Typography variant="s2" color="text.secondary">
              {`${pooledModels.length} ${pooledModels.length === 1 ? "model" : "models"} · ${connectedProviderCount} ${connectedProviderCount === 1 ? "provider" : "providers"}`}
            </Typography>
            {!poolsQuery.isLoading && (
              <Typography
                variant="s3"
                color="text.secondary"
                data-testid="models-last-synced"
              >
                Last synced: {formattedSync}
              </Typography>
            )}
          </Stack>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            <Button
              size="small"
              variant="outlined"
              onClick={handleRefresh}
              disabled={refreshModels.isPending}
              data-testid="models-refresh-btn"
            >
              {refreshModels.isPending ? "Refreshing..." : "Refresh models"}
            </Button>
            <Button
              size="small"
              variant="outlined"
              component={RouterLink}
              href={paths.dashboard.gateway.accounts}
            >
              Manage connected accounts
            </Button>
          </Stack>
        </Stack>

        <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
          {pooledModels.slice(0, 10).map((m) => (
            <Chip
              key={`${m.provider}-${m.id}`}
              size="small"
              variant="outlined"
              label={m.id}
            />
          ))}
        </Stack>
      </Stack>
    </Box>
  );
}
