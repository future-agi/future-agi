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
import ViewerLock from "../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";

const DIGEST_LABELS = Object.freeze([
  { key: "environment_digest", label: "Environment digest" },
  { key: "suite_digest", label: "Suite digest" },
  { key: "public_suite_digest", label: "Public suite digest" },
]);

export default function ForkAction({
  entry,
  privateRegistryEnabled = false,
  canEdit = true,
  onForked = null,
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

  const isForkable =
    privateRegistryEnabled === true &&
    Boolean(entry?.can_fork) &&
    Boolean(entry?.hub_handle) &&
    Boolean(entry?.hub_name);

  if (!isForkable) return null;

  const handleFork = async () => {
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
  const digests = forkResult?.digests || {};
  const visibleDigests = DIGEST_LABELS.filter((item) => Boolean(digests[item.key]));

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
            Create a private copy in your organization registry with identical
            release digests.
          </Typography>
        </Box>

        <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canEdit || forkMutation.isPending || Boolean(forkResult)}
            aria-busy={forkMutation.isPending ? "true" : undefined}
            startIcon={
              forkMutation.isPending ? (
                <CircularProgress size={14} color="inherit" />
              ) : (
                <Iconify icon="solar:branching-paths-up-linear" width={15} />
              )
            }
            onClick={handleFork}
            sx={{ borderColor: "divider", flexShrink: 0 }}
          >
            {forkMutation.isPending ? "Forking…" : forkResult ? "Forked" : "Fork"}
          </Button>
        </ViewerLock>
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
          <Stack spacing={1}>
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
                  {forkResult.created
                    ? "Forked copy created"
                    : "Forked copy ready"}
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
                <Typography
                  sx={{
                    typography: "code_sm",
                    color: "text.secondary",
                    overflowWrap: "anywhere",
                  }}
                >
                  {[
                    forkResult.ref,
                    forkResult.version ? `v${forkResult.version}` : "",
                    forkResult.visibility || "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              </Box>

              {onViewOrganizationCatalogue && (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  endIcon={
                    <Iconify icon="solar:arrow-right-linear" width={14} />
                  }
                  onClick={() => onViewOrganizationCatalogue(forkResult)}
                  sx={{ borderColor: "divider", flexShrink: 0 }}
                >
                  View in Organization catalogue
                </Button>
              )}
            </Stack>

            {forkResult.forked_from?.ref && (
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  overflowWrap: "anywhere",
                }}
              >
                {`Forked from ${forkResult.forked_from.ref}${
                  forkResult.forked_from.version
                    ? `@${forkResult.forked_from.version}`
                    : ""
                }`}
              </Typography>
            )}

            {visibleDigests.length > 0 && (
              <Stack spacing={0.25}>
                {visibleDigests.map((item) => (
                  <Typography
                    key={item.key}
                    sx={{
                      typography: "code_sm",
                      color: "text.secondary",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {`${item.label}: ${digests[item.key]}`}
                  </Typography>
                ))}
              </Stack>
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
    hub_ref: PropTypes.string,
    hub_handle: PropTypes.string,
    hub_name: PropTypes.string,
    hub_version: PropTypes.string,
    can_fork: PropTypes.bool,
  }),
  privateRegistryEnabled: PropTypes.bool,
  canEdit: PropTypes.bool,
  onForked: PropTypes.func,
  onViewOrganizationCatalogue: PropTypes.func,
};
