import React, { useState } from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { OFFICIAL_16_PROVIDERS } from "../../providers/providerBrands";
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

  const handleRefresh = async () => {
    try {
      const res = await refreshModels.mutateAsync();
      setLastSyncedAt(res?.last_refreshed_at || new Date().toISOString());
      setSyncedCount(res?.model_count ?? null);
      enqueueSnackbar(
        `Model list refreshed (${res?.model_count ?? 0} models across ${res?.provider_count ?? 16} providers)`,
        { variant: "success" },
      );
    } catch (err) {
      enqueueSnackbar(extractPoolError(err, "Could not refresh models"), {
        variant: "error",
      });
    }
  };

  const formattedSync = lastSyncedAt
    ? new Date(lastSyncedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : "Auto-sync every 30m";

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
            <Typography variant="subtitle2" fontWeight={600}>
              Connected Accounts & 16-Provider Frontier Catalog
            </Typography>
            <Chip
              size="small"
              color="success"
              variant="outlined"
              label={
                pooledModels.length > 0
                  ? `${pooledModels.length} Available via Connected Account`
                  : `${OFFICIAL_16_PROVIDERS.length} Official Providers Ready`
              }
            />
            <Typography variant="caption" color="text.secondary" data-testid="models-last-synced">
              Last synced: {formattedSync}
              {syncedCount ? ` · ${syncedCount} models` : ""}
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
