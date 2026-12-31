import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useForkEnvHubEntry } from "src/api/env-hub/registry";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { dsRadius } from "src/theme/ds-tokens";
import { canAddHubEntryToWorkspace } from "../catalogue/catalogueParams";
import ViewerLock from "../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";

export default function ForkAction({
  entry,
  privateRegistryEnabled = false,
  canEdit = true,
  onForked = null,
  onUseAdded = null,
  onViewOrganizationCatalogue = null,
}) {
  const forkMutation = useForkEnvHubEntry();
  const [forkResult, setForkResult] = useState(null);
  const [forkError, setForkError] = useState(null);
  const idempotencyKeyRef = useRef(null);

  const entryKey = entry?.entry_key || "";

  useEffect(() => {
    setForkResult(null);
    setForkError(null);
    idempotencyKeyRef.current = null;
  }, [entryKey]);

  const isAddable = canAddHubEntryToWorkspace(entry, privateRegistryEnabled);

  if (!isAddable) return null;

  const handleAdd = async () => {
    if (!canEdit || forkMutation.isPending) return;
    setForkError(null);
    if (!idempotencyKeyRef.current) {
      idempotencyKeyRef.current = harnessIdempotencyKey();
    }

    try {
      const result = await forkMutation.mutateAsync({
        handle: entry.hub_handle,
        name: entry.hub_name,
        version: entry.hub_version || undefined,
        idempotencyKey: idempotencyKeyRef.current,
      });
      setForkResult(result);
      idempotencyKeyRef.current = null;
      onForked?.(result);
    } catch (requestError) {
      setForkError(requestError);
    }
  };

  const sourceRef = entry.hub_ref || `@${entry.hub_handle}/${entry.hub_name}`;
  const handleUseAction = onUseAdded || onViewOrganizationCatalogue;

  return (
    <Stack spacing={1.25} data-testid="fork-action-section">
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              color: "text.primary",
              overflowWrap: "anywhere",
            }}
          >
            {entry.hub_version
              ? `${sourceRef} · v${entry.hub_version}`
              : sourceRef}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Adds this sealed environment to your workspace so you can run your
            agents against it.
          </Typography>
        </Box>

        {!forkResult && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!canEdit || forkMutation.isPending}
              aria-busy={forkMutation.isPending ? "true" : undefined}
              startIcon={
                forkMutation.isPending ? (
                  <CircularProgress size={14} color="inherit" />
                ) : (
                  <Iconify icon="solar:add-circle-linear" width={15} />
                )
              }
              onClick={handleAdd}
              sx={{ flexShrink: 0 }}
            >
              {forkMutation.isPending ? "Adding…" : "Add to my environments"}
            </Button>
          </ViewerLock>
        )}
      </Stack>

      {forkError && (
        <Alert severity="error" data-testid="fork-action-error">
          <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
            {errorMessage(forkError)}
          </Typography>
        </Alert>
      )}

      {forkResult && (
        <Box
          data-testid="fork-action-result"
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "status.success.border",
            borderRadius: `${dsRadius.md}px`,
            bgcolor: "status.success.bg",
          }}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            justifyContent="space-between"
            spacing={1}
          >
            <Box sx={{ minWidth: 0 }}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  color: "status.success.fg",
                }}
              >
                Added — Use with my agent
              </Typography>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 500,
                  color: "text.primary",
                  overflowWrap: "anywhere",
                }}
              >
                {forkResult.title || forkResult.ref}
              </Typography>
              {(forkResult.ref || forkResult.version) && (
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    overflowWrap: "anywhere",
                  }}
                >
                  {[
                    forkResult.ref,
                    forkResult.version ? `v${forkResult.version}` : "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              )}
            </Box>

            {handleUseAction && (
              <Button
                size="small"
                variant="contained"
                color="primary"
                endIcon={
                  <Iconify icon="solar:arrow-right-linear" width={14} />
                }
                onClick={() => handleUseAction(forkResult)}
                sx={{ flexShrink: 0 }}
              >
                Use with my agent
              </Button>
            )}
          </Stack>
        </Box>
      )}
    </Stack>
  );
}

ForkAction.propTypes = {
  entry: PropTypes.shape({
    entry_key: PropTypes.string,
    source_kind: PropTypes.string,
    primary_action: PropTypes.string,
    hub_ref: PropTypes.string,
    hub_handle: PropTypes.string,
    hub_name: PropTypes.string,
    hub_version: PropTypes.string,
    can_fork: PropTypes.bool,
  }),
  privateRegistryEnabled: PropTypes.bool,
  canEdit: PropTypes.bool,
  onForked: PropTypes.func,
  onUseAdded: PropTypes.func,
  onViewOrganizationCatalogue: PropTypes.func,
};
