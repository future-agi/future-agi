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
  useAccountPoolModels,
  useRefreshPoolModels,
} from "../../providers/hooks/useAccountPools";

export default function ConnectedAccountModelsStrip() {
  const modelsQuery = useAccountPoolModels();
  const refreshModels = useRefreshPoolModels();
  const [lastSyncedAt, setLastSyncedAt] = useState(null);
  const [syncedCount, setSyncedCount] = useState(null);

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
      const liveSynced = res?.live_synced ?? 0;
      const liveFailed = res?.live_failed ?? 0;
      const staticCount = res?.static_fallback_count ?? 0;
      const skippedCount = res?.skipped_count ?? 0;
      const liveModelCount =
        typeof res?.live_model_count === "number" ? res.live_model_count : 0;
      if (liveSynced > 0) {
        setSyncedCount(liveModelCount);
      }
      const activeProvCount =
        typeof res?.connected_provider_count === "number"
          ? res.connected_provider_count
          : connectedProviderCount;
      const providersText =
        activeProvCount > 0
          ? ` across ${activeProvCount} ${activeProvCount === 1 ? "provider" : "providers"}`
          : "";
      const firstErr = res?.errors?.[0]?.error;

      if (liveSynced > 0 && liveFailed > 0) {
        enqueueSnackbar(
          `Refreshed ${liveModelCount} live ${liveModelCount === 1 ? "model" : "models"}${providersText} (${liveFailed} account sync failed${firstErr ? `: ${firstErr}` : ""})`,
          { variant: "warning" },
        );
      } else if (liveSynced > 0) {
        enqueueSnackbar(
          `Model list refreshed (${liveModelCount} live ${liveModelCount === 1 ? "model" : "models"}${providersText})`,
          { variant: "success" },
        );
      } else if (liveFailed > 0) {
        enqueueSnackbar(
          `Model sync failed for ${liveFailed} ${liveFailed === 1 ? "account" : "accounts"}${firstErr ? `: ${firstErr}` : ""}`,
          { variant: "error" },
        );
      } else if (staticCount > 0) {
        enqueueSnackbar(
          `Using default list, not synced (${staticCount} ${staticCount === 1 ? "model" : "models"}${providersText})`,
          { variant: "info" },
        );
      } else if (skippedCount > 0 || activeProvCount > 0 || pooledModels.length > 0) {
        enqueueSnackbar(
          "Nothing refreshed: you can refresh only accounts you manage",
          { variant: "info" },
        );
      } else {
        enqueueSnackbar("No connected accounts to refresh. Connect an account first.", {
          variant: "info",
        });
      }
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
          <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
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
            <Typography variant="s3" color="text.secondary" data-testid="models-last-synced">
              Last synced: {formattedSync}
              {syncedCount != null ? ` · ${syncedCount} models` : ""}
            </Typography>
          </Stack>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            <Button
              size="small"
              variant="outlined"
              onClick={handleRefresh}
              disabled={refreshModels.isPending}
              data-testid="models-refresh-list-btn"
            >
              {refreshModels.isPending ? "Refreshing..." : "Refresh Model List"}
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
