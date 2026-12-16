import React from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  useAccountPoolModels,
} from "../../providers/hooks/useAccountPools";

// Backend routes GET /agentcc/account-pools/models and POST /agentcc/account-pools/models/refresh
// are not yet installed on dev.
const POOL_MODELS_ROUTES_AVAILABLE = false;

export default function ConnectedAccountModelsStrip() {
  const modelsQuery = useAccountPoolModels({
    enabled: POOL_MODELS_ROUTES_AVAILABLE,
  });

  const pooledModels = Array.isArray(modelsQuery.data?.models)
    ? modelsQuery.data.models
    : [];
  const connectedProviderCount = new Set(
    pooledModels.map((m) => m?.provider).filter(Boolean),
  ).size;

  const effectiveSyncTime = modelsQuery.data?.last_refreshed_at || null;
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
            </Typography>
          </Stack>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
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
