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
  useRefreshPoolModels,
} from "../../providers/hooks/useAccountPools";
import { refreshModelsToast } from "../../providers/refreshModelsToast";

// Backend routes GET /agentcc/account-pools/models and POST /agentcc/account-pools/models/refresh
// are not yet installed on dev.

export default function ConnectedAccountModelsStrip() {
  const modelsQuery = useAccountPoolModels({
    enabled: POOL_MODELS_ROUTES_AVAILABLE,
  });
  const refreshModels = useRefreshPoolModels();
  const [lastSyncedAt, setLastSyncedAt] = useState(null);

  const pooledModels = Array.isArray(modelsQuery.data?.models)
    ? modelsQuery.data.models
    : [];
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

  const effectiveSyncTime =
    lastSyncedAt || modelsQuery.data?.last_refreshed_at || null;
  const formattedSync = effectiveSyncTime
    ? new Date(effectiveSyncTime).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : "Not synced yet";

  return (
    <Box
      data-testid="connected-account-models-strip"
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
            <Typography variant="m3" fontWeight={600}>
              Connected account models
            </Typography>
            <Chip
              size="small"
              color={pooledModels.length > 0 ? "success" : "default"}
              variant="outlined"
              label={
                pooledModels.length > 0
                  ? `${pooledModels.length} ${pooledModels.length === 1 ? "model" : "models"} · ${connectedProviderCount} ${connectedProviderCount === 1 ? "provider" : "providers"}`
                  : "No connected accounts yet"
              }
            />
            <Typography
              variant="s3"
              color="text.secondary"
              data-testid="models-last-synced"
            >
              Last synced: {formattedSync}
            </Typography>
          </Stack>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            <Button
              size="small"
              variant="outlined"
              onClick={handleRefresh}
              disabled={refreshModels.isPending}
              data-testid="models-refresh-btn"
            >
              {refreshModels.isPending ? "Refreshing..." : "Refresh Models"}
            </Button>
            <Button
              size="small"
              variant="text"
              component={RouterLink}
              href={paths.dashboard.gateway.accounts}
            >
              Manage Connected Accounts
            </Button>
          </Stack>
        </Stack>

        {pooledModels.length > 0 && (
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
            {pooledModels.slice(0, 10).map((m) => (
              <Chip
                key={`${m.provider}-${m.id}`}
                size="small"
                color="primary"
                variant="outlined"
                label={`${m.id} · Available via Connected Account`}
              />
            ))}
          </Stack>
        )}
      </Stack>
    </Box>
  );
}
