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

export default function ConnectedAccountModelsStrip() {
  // Every member opens this page: silent keeps a gateway refusal of this list
  // from signing them out.
  const modelsQuery = useAccountPoolModels({
    enabled: POOL_MODELS_ROUTES_AVAILABLE,
    silent: true,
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

  // The list leaves out paused accounts and accounts without models, so an
  // empty one does not mean that no account is connected; a failed read says
  // nothing about either.
  let summary = null;
  if (pooledModels.length > 0) {
    summary = `${pooledModels.length} ${pooledModels.length === 1 ? "model" : "models"} · ${connectedProviderCount} ${connectedProviderCount === 1 ? "provider" : "providers"}`;
  } else if (modelsQuery.isError) {
    summary = "Model list unavailable";
  } else if (!modelsQuery.isPending) {
    summary = "No connected account models yet";
  }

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
            {summary && (
              <Chip
                size="small"
                color={pooledModels.length > 0 ? "success" : "default"}
                variant="outlined"
                label={summary}
              />
            )}
            {/* The list does not say when it was synced; a refresh does. */}
            {lastSyncedAt && (
              <Typography
                variant="s3"
                color="text.secondary"
                data-testid="models-last-synced"
              >
                Last synced:{" "}
                {new Date(lastSyncedAt).toLocaleTimeString([], {
                  hour: "2-digit",
                  minute: "2-digit",
                })}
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
