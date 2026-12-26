import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
/* eslint-disable react/prop-types */
import React, { useEffect } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Skeleton,
  Tooltip,
  Alert,
  Chip,
  Button,
  IconButton,
  Autocomplete,
  MenuItem,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { FIELD_ROW_KEEP, fieldRowSx } from "../components/frame/fieldRow";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { useProviderHealth } from "../providers/hooks/useGatewayConfig";
import { useTyped } from "./typedEntries";

const ModelMapConfigTab = ({
  modelMap,
  onChange,
  gatewayId,
  // What is typed and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const map = modelMap || {};
  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const newModelName = typed.mapModel ?? "";
  const newProviderId = typed.mapProvider ?? "";
  const providerQuery = useProviderHealth(gatewayId);
  const providers = Array.isArray(providerQuery.data?.providers)
    ? providerQuery.data.providers
    : [];
  const providerReadFailed =
    providerQuery.isError || Boolean(providerQuery.error);
  const selectedProvider = providers.find(
    (provider) => provider.id === newProviderId,
  );
  // A chosen provider that is no longer offered must not be saved unseen.
  const providerGone =
    Boolean(newProviderId && providerQuery.data) &&
    (!selectedProvider || selectedProvider.pushed === false);
  useEffect(() => {
    if (providerGone) type({ mapProvider: "" });
  });
  const canAdd = Boolean(
    gatewayId &&
      newModelName.trim() &&
      selectedProvider &&
      selectedProvider.pushed !== false &&
      !providerReadFailed &&
      !providerQuery.isLoading &&
      !Object.prototype.hasOwnProperty.call(map, newModelName.trim()),
  );

  const entries = Object.entries(map);

  const addMapping = () => {
    const model = newModelName.trim();
    const provider = newProviderId.trim();
    if (!canAdd) return;
    onChange({ ...map, [model]: provider });
    type({ mapModel: "", mapProvider: "" });
  };

  const removeMapping = (modelName) => {
    requestRemoval(`Model mapping ${modelName}`, () => {
      const updated = { ...map };
      delete updated[modelName];
      onChange(updated);
    });
  };

  return (
    <Box>
      {confirmation}
      <Typography variant="m3" component="h3" sx={{ mb: 1 }}>
        Model map
      </Typography>

      <Box>
        <Stack direction="row" spacing={0.5} alignItems="center" sx={{ mb: 2 }}>
          <Typography variant="s1" color="text.secondary">
            Send a model name to one of your organization&apos;s providers. If
            that provider lists exactly one model, the name works as an alias.
          </Typography>
          <Tooltip title="A mapped name is used only when the provider is one of your organization's own (enabled, with a key). Unmapped models go to the first provider that lists them, sorted by provider ID, unless a routing strategy spreads them.">
            <IconButton size="small" aria-label="More about model mapping">
              <Icon icon="solar:info-circle-linear" width={14} />
            </IconButton>
          </Tooltip>
        </Stack>

        {entries.length === 0 && (
          <Typography variant="s1" color="text.secondary" sx={{ mb: 2 }}>
            No model mappings configured. Add mappings to route specific models
            to specific providers.
          </Typography>
        )}

        {entries.length > 0 && (
          <Stack spacing={1} sx={{ mb: 2 }}>
            {entries.map(([modelName, providerId]) => (
              <Stack
                key={modelName}
                direction="row"
                spacing={1}
                alignItems="center"
              >
                <Chip label={modelName} size="small" variant="outlined" />
                <Icon icon="solar:arrow-right-linear" width={14} />
                <Chip label={providerId} size="small" variant="outlined" />
                <IconButton
                  size="small"
                  aria-label={`Remove model mapping ${modelName}`}
                  onClick={() => removeMapping(modelName)}
                >
                  <Icon icon="solar:trash-bin-trash-linear" width={14} />
                </IconButton>
              </Stack>
            ))}
          </Stack>
        )}

        {!gatewayId ? (
          <Alert severity="info" sx={{ mb: 2 }}>
            Select a gateway to choose a configured provider.
          </Alert>
        ) : providerReadFailed ? (
          <Alert
            severity="warning"
            sx={{ mb: 2 }}
            action={
              <Button
                size="small"
                variant="outlined"
                onClick={() => providerQuery.refetch()}
                disabled={providerQuery.isFetching}
              >
                Try again
              </Button>
            }
          >
            Could not load configured providers. Existing mappings are
            unchanged.
          </Alert>
        ) : providerQuery.isLoading ? (
          <Box
            role="status"
            aria-label="Loading configured providers"
            sx={{ mb: 2 }}
          >
            <Skeleton variant="rounded" height={36} sx={{ maxWidth: 480 }} />
          </Box>
        ) : providerQuery.data && providers.length === 0 ? (
          <Alert severity="info" sx={{ mb: 2 }}>
            No configured providers. Add one on the Providers page before
            creating a mapping.
          </Alert>
        ) : null}
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={1}
          alignItems={{ xs: "stretch", sm: "center" }}
          sx={(theme) => ({ [theme.breakpoints.up("sm")]: fieldRowSx })}
        >
          {/* It empties its text without an event when it mounts: what was
              typed before a change of tab stays. */}
          <Autocomplete
            className={FIELD_ROW_KEEP}
            freeSolo
            options={availableModels.filter((m) => !map[m])}
            inputValue={newModelName}
            onInputChange={(e, val) => e && type({ mapModel: val })}
            onChange={(_, val) => {
              if (val) {
                type({ mapModel: val });
              }
            }}
            renderInput={(params) => (
              <TextField
                {...params}
                size="small"
                label="Model name"
                placeholder="Model name (e.g. gpt-5-mini)"
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addMapping();
                  }
                }}
              />
            )}
            sx={{ width: 220 }}
          />
          <Icon icon="solar:arrow-right-linear" width={14} />
          <TextField
            select
            size="small"
            label="Configured provider"
            value={selectedProvider ? newProviderId : ""}
            disabled={
              !gatewayId ||
              providerReadFailed ||
              providerQuery.isLoading ||
              providers.length === 0
            }
            onChange={(e) => type({ mapProvider: e.target.value })}
            sx={{ minWidth: 220, flex: 1 }}
          >
            <MenuItem value="">None</MenuItem>
            {providers.map((provider) => (
              <MenuItem
                key={provider.id}
                value={provider.id}
                disabled={provider.pushed === false}
              >
                {provider.display_name || provider.name || provider.id} ·{" "}
                {provider.id} ·{" "}
                {Array.isArray(provider.models)
                  ? `${provider.models.length} configured model${provider.models.length === 1 ? "" : "s"}`
                  : "Models not reported"}
                {provider.pushed === false ? " · Not sent to gateway" : ""}
              </MenuItem>
            ))}
          </TextField>
          <Button
            size="small"
            variant="outlined"
            disabled={!canAdd}
            onClick={addMapping}
          >
            Add
          </Button>
        </Stack>
        {selectedProvider && !providerReadFailed && (
          <Typography variant="s1" color="text.secondary" sx={{ mt: 1 }}>
            {selectedProvider.models?.length === 1
              ? `This alias will be sent as ${selectedProvider.models[0]}.`
              : "This provider doesn't list exactly one model, so the mapped name is sent as is; confirm the provider accepts it."}{" "}
            Configured models are not a live health check.
          </Typography>
        )}
      </Box>
    </Box>
  );
};

export default ModelMapConfigTab;
