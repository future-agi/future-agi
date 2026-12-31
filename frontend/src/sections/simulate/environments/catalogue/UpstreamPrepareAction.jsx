import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  envHubUpstreamPrepareKey,
  useEnvHubUpstreamPrepareStatus,
  usePrepareEnvHubUpstreamEntry,
} from "src/api/env-hub/registry";
import { envHubKeys } from "src/api/env-hub/keys";
import { HARNESS_CATALOGUE_KEY } from "src/api/harness/releases";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { dsRadius } from "src/theme/ds-tokens";
import ViewerLock from "../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { T12, T13 } from "../buildDrawer/drawerStyles";
import { FALLBACK_LABELS, resolvePollDelayMs } from "./catalogueParams";

const DEFAULT_POLL_SECONDS = 4;
const DEFAULT_POLL_INTERVAL_MS = DEFAULT_POLL_SECONDS * 1000;
const POLLING_STATUSES = new Set(["queued", "materializing", "certifying"]);
const NON_RETRYABLE_ERROR_CODES = new Set([
  "BYO_ONLY",
  "UPSTREAM_GONE",
  "NOT_CERTIFIABLE",
]);
const COPY_FEEDBACK_MS = 2000;

const TIER_BADGE_SX = {
  ...T12,
  display: "inline-flex",
  alignItems: "center",
  fontWeight: 600,
  px: 0.75,
  py: 0.25,
  borderRadius: "4px",
  border: "1px solid",
  whiteSpace: "nowrap",
};

const ECOSYSTEM_BADGE_SX = {
  ...T12,
  display: "inline-flex",
  alignItems: "center",
  fontWeight: 500,
  px: 0.75,
  py: 0.25,
  borderRadius: "4px",
  border: "1px solid",
  borderColor: "divider",
  color: "text.secondary",
  bgcolor: "background.paper",
  whiteSpace: "nowrap",
};

const extractPrepareError = (err) => {
  const payload = err?.response?.data || err || {};
  const statusCode =
    err?.response?.status ?? err?.statusCode ?? payload?.statusCode;
  const code = String(payload?.code || err?.code || "").toUpperCase();
  const cliCommand =
    typeof payload?.cli_command === "string" ? payload.cli_command.trim() : "";

  if (statusCode === 409 && (code === "BYO_ONLY" || !code)) {
    return {
      code: "BYO_ONLY",
      message:
        payload?.message ||
        "This environment is BYO-only due to upstream license restrictions and cannot be fetched by Future AGI servers.",
      cliCommand,
      retryable: false,
    };
  }
  if (statusCode === 410 || code === "UPSTREAM_GONE") {
    return {
      code: "UPSTREAM_GONE",
      message:
        payload?.message ||
        "This upstream environment has been removed or tombstoned and is no longer available.",
      cliCommand: "",
      retryable: false,
    };
  }
  if (statusCode === 422 || code === "NOT_CERTIFIABLE") {
    return {
      code: "NOT_CERTIFIABLE",
      message:
        payload?.message ||
        "This upstream environment failed certification and cannot be sealed for Platform runs.",
      cliCommand: "",
      retryable: false,
    };
  }
  return {
    code: code || "PREPARE_FAILED",
    message: errorMessage(err, "Couldn't import this environment right now."),
    cliCommand,
    retryable: !NON_RETRYABLE_ERROR_CODES.has(code),
  };
};

const statusProgressCopy = (status) => {
  if (status === "queued") {
    return "Queued for import…";
  }
  if (status === "certifying") {
    return "Running certification checks…";
  }
  return "Importing & building package…";
};

const deriveInitialStateFromEntry = (entry) => {
  const acquisition =
    entry?.acquisition?.kind === "upstream_prepare"
      ? entry.acquisition
      : entry?.acquisition || null;
  const status = acquisition?.state ?? entry?.upstream_state ?? null;
  const stale = Boolean(acquisition?.stale);
  const error =
    status === "failed"
      ? {
          code: acquisition?.error_code || "PREPARE_FAILED",
          message:
            acquisition?.error_message ||
            "Import failed. Click Retry import to try again.",
          cliCommand: "",
          retryable: true,
        }
      : null;
  return {
    status,
    stale,
    error,
    pollAfterSeconds:
      typeof acquisition?.poll_after_seconds === "number"
        ? acquisition.poll_after_seconds
        : null,
  };
};

function CopyCommandBlock({ command }) {
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef(null);

  useEffect(
    () => () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    },
    [],
  );

  const handleCopy = async () => {
    if (!command) return;
    try {
      await navigator.clipboard?.writeText(command);
      setCopied(true);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopied(false), COPY_FEEDBACK_MS);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        px: 1.25,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.sm ?? 6}px`,
        bgcolor: "background.paper",
      }}
    >
      <Box
        component="code"
        data-testid="upstream-byo-cli-command"
        sx={{
          flex: 1,
          minWidth: 0,
          fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
          fontSize: 12,
          color: "text.primary",
          overflowWrap: "anywhere",
          userSelect: "all",
        }}
      >
        {command}
      </Box>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        data-testid="upstream-byo-copy-button"
        onClick={handleCopy}
        startIcon={
          <Iconify
            icon={copied ? "solar:check-circle-linear" : "solar:copy-linear"}
            width={14}
          />
        }
        sx={{ borderColor: "divider", flexShrink: 0 }}
      >
        {copied ? "Copied" : "Copy"}
      </Button>
    </Stack>
  );
}

CopyCommandBlock.propTypes = {
  command: PropTypes.string.isRequired,
};

/**
 * Upstream ecosystem drawer panel for Tier 2 (pull-through on-demand preparation)
 * and Tier 3 (BYO zero-storage CLI import) environments.
 *
 * Server-driven: hydrates progress from `entry.acquisition` / `entry.upstream_state`,
 * initiates or retries via POST once on button click, and polls read-only GET
 * while `materializing` or `certifying`.
 */
export default function UpstreamPrepareAction({
  entry,
  canEdit = true,
  onPrepared = null,
  onPreparingChange = null,
  pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
}) {
  const queryClient = useQueryClient();
  const prepareMutation = usePrepareEnvHubUpstreamEntry();
  const entryKey = entry?.entry_key || "";
  const entrySnapshot = deriveInitialStateFromEntry(entry);

  const [postState, setPostState] = useState(() => ({
    entryKey,
    status: null,
    stale: false,
    error: null,
    pollAfterSeconds: null,
    result: null,
  }));

  const notifiedSealedRef = useRef(null);

  // Reset local POST override when switching to a different entry.
  useEffect(() => {
    setPostState({
      entryKey,
      status: null,
      stale: false,
      error: null,
      pollAfterSeconds: null,
      result: null,
    });
    notifiedSealedRef.current = null;
  }, [entryKey]);

  const activePostState = postState.entryKey === entryKey ? postState : null;

  const isByo = Boolean(entry?.byo_only);
  const hasHubTarget = Boolean(entry?.hub_handle && entry?.hub_name);
  const isActivelyAcquiringUpstream = Boolean(
    entry?.acquisition?.kind === "upstream_prepare" ||
      POLLING_STATUSES.has(entry?.upstream_state) ||
      entry?.upstream_state === "failed",
  );
  const isPreparable = Boolean(
    !isByo &&
      (entry?.can_prepare ||
        entry?.primary_action === "prepare" ||
        isActivelyAcquiringUpstream ||
        activePostState?.status === "sealed"),
  );

  // Determine whether we have an active prepare that should be polled via GET.
  const seededStatus = activePostState?.status ?? entrySnapshot.status;
  const seededStale =
    activePostState?.status != null
      ? activePostState.stale
      : entrySnapshot.stale;

  const fallbackDelayMs =
    typeof activePostState?.pollAfterSeconds === "number"
      ? resolvePollDelayMs(
          { poll_after_seconds: activePostState.pollAfterSeconds },
          pollIntervalMs,
        )
      : typeof entrySnapshot.pollAfterSeconds === "number"
        ? resolvePollDelayMs(
            { poll_after_seconds: entrySnapshot.pollAfterSeconds },
            pollIntervalMs,
          )
        : pollIntervalMs;

  const pollCandidate =
    !isByo &&
    hasHubTarget &&
    POLLING_STATUSES.has(seededStatus) &&
    !seededStale &&
    !activePostState?.error;

  const statusQuery = useEnvHubUpstreamPrepareStatus({
    handle: entry?.hub_handle,
    name: entry?.hub_name,
    version: entry?.hub_version || undefined,
    enabled: pollCandidate,
    refetchInterval: (query) => {
      if (query?.state?.status === "error") return false;
      const payload = query?.state?.data;
      if (!payload) return fallbackDelayMs;
      if (payload.stale || !POLLING_STATUSES.has(payload.status)) return false;
      return resolvePollDelayMs(payload, fallbackDelayMs);
    },
  });

  const polledData = pollCandidate ? statusQuery.data : null;
  const polledError =
    pollCandidate && statusQuery.isError
      ? extractPrepareError(statusQuery.error)
      : null;

  const effectiveStatus = polledData?.status ?? seededStatus;
  const effectiveStale = Boolean(
    polledData ? polledData.stale : seededStale,
  );

  let effectiveError = activePostState?.error || polledError || null;
  if (!effectiveError && effectiveStatus === "failed") {
    effectiveError = {
      code:
        polledData?.error_code ||
        entrySnapshot.error?.code ||
        "PREPARE_FAILED",
      message:
        polledData?.error_message ||
        entrySnapshot.error?.message ||
        "Import failed. Click Retry import to try again.",
      cliCommand: "",
      retryable: true,
    };
  } else if (
    !effectiveError &&
    (effectiveStatus === "tombstoned" || polledData?.status === "tombstoned")
  ) {
    effectiveError = {
      code: "UPSTREAM_GONE",
      message:
        polledData?.error_message ||
        "This upstream environment has been removed or tombstoned and is no longer available.",
      cliCommand: "",
      retryable: false,
    };
  } else if (
    !effectiveError &&
    (effectiveStatus === "refused" || polledData?.status === "refused")
  ) {
    effectiveError = {
      code: "NOT_CERTIFIABLE",
      message:
        polledData?.error_message ||
        "This upstream environment failed certification and cannot be sealed for Platform runs.",
      cliCommand: "",
      retryable: false,
    };
  } else if (
    !effectiveError &&
    polledData &&
    polledData.status !== "sealed" &&
    !POLLING_STATUSES.has(polledData.status) &&
    polledData.status !== "pointer" &&
    polledData.status !== "discovered"
  ) {
    effectiveError = {
      code: "UNEXPECTED_STATUS",
      message: polledData.status
        ? `Unexpected import status "${polledData.status}". Please try again.`
        : "Received an unexpected response while importing this environment.",
      cliCommand: "",
      retryable: true,
    };
  }

  const isPolling =
    POLLING_STATUSES.has(effectiveStatus) &&
    !effectiveStale &&
    !effectiveError;
  const isBusy = prepareMutation.isPending || isPolling;
  const isSealed = effectiveStatus === "sealed";
  const showRetry =
    effectiveStale ||
    effectiveStatus === "failed" ||
    Boolean(effectiveError?.retryable);

  // Notify parent when background preparation is actively running so drawer close
  // can fire the informative toast immediately.
  useEffect(() => {
    onPreparingChange?.(Boolean(isBusy));
  }, [isBusy, onPreparingChange]);

  useEffect(
    () => () => {
      onPreparingChange?.(false);
    },
    [onPreparingChange],
  );

  // When GET polling transitions to `sealed`, invalidate catalogue & notify parent once.
  useEffect(() => {
    if (!isSealed || !entryKey) return;
    if (notifiedSealedRef.current === entryKey) return;
    const sealedPayload = polledData || activePostState?.result;
    if (!sealedPayload) return;
    notifiedSealedRef.current = entryKey;
    queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
    queryClient.invalidateQueries({ queryKey: envHubKeys.registry() });
    onPrepared?.(sealedPayload);
  }, [isSealed, entryKey, polledData, activePostState?.result, queryClient, onPrepared]);

  if (!entry || (!isByo && !isPreparable)) {
    return null;
  }

  const ecosystemLabel = entry?.upstream_ecosystem
    ? FALLBACK_LABELS.ecosystem?.[entry.upstream_ecosystem] ||
      entry.upstream_ecosystem
    : null;

  if (isByo) {
    const cliCommand =
      (entry.upstream_byo_cli_command || "").trim() ||
      `alk env import ${entry.hub_ref || entry.name}`;

    return (
      <Stack
        spacing={1.25}
        data-testid="upstream-byo-section"
        sx={{
          p: 1.5,
          border: "1px solid",
          borderColor: "status.warning.border",
          borderRadius: `${dsRadius.md}px`,
          bgcolor: "status.warning.bg",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
        >
          <Box
            component="span"
            data-testid="upstream-tier-badge"
            sx={{
              ...TIER_BADGE_SX,
              color: "status.warning.fg",
              borderColor: "status.warning.border",
              bgcolor: "background.paper",
            }}
          >
            Tier 3 · BYO (Zero Server Storage)
          </Box>
          {ecosystemLabel && (
            <Box component="span" sx={ECOSYSTEM_BADGE_SX}>
              {ecosystemLabel}
            </Box>
          )}
        </Stack>

        <Typography sx={{ ...T12, color: "text.secondary" }}>
          Future AGI stores zero bytes for restricted or non-commercial licenses.
          Import and run this environment locally with ALK using the command
          below.
        </Typography>

        <CopyCommandBlock command={cliCommand} />

        {entry.upstream_url && (
          <Box>
            <Link
              href={entry.upstream_url}
              target="_blank"
              rel="noopener noreferrer"
              underline="always"
              sx={{
                ...T12,
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
              }}
            >
              View upstream source
              <Iconify icon="solar:arrow-right-up-linear" width={12} />
            </Link>
          </Box>
        )}
      </Stack>
    );
  }

  const handlePrepareClick = async () => {
    if (!canEdit || !hasHubTarget || isBusy) return;
    const prepareKey = envHubUpstreamPrepareKey(
      entry.hub_handle,
      entry.hub_name,
    );
    queryClient.removeQueries({ queryKey: prepareKey });
    setPostState({
      entryKey,
      status: null,
      stale: false,
      error: null,
      pollAfterSeconds: null,
      result: null,
    });

    try {
      const result = await prepareMutation.mutateAsync({
        handle: entry.hub_handle,
        name: entry.hub_name,
        version: entry.hub_version || undefined,
      });

      const nextStatus =
        typeof result?.status === "string" ? result.status : "";

      if (nextStatus === "sealed") {
        setPostState({
          entryKey,
          status: "sealed",
          stale: false,
          error: null,
          pollAfterSeconds: null,
          result,
        });
        return;
      }

      if (nextStatus === "failed") {
        setPostState({
          entryKey,
          status: "failed",
          stale: false,
          error: {
            code: result?.error_code || "PREPARE_FAILED",
            message:
              result?.error_message ||
              "Import failed. Click Retry import to try again.",
            cliCommand: "",
            retryable: true,
          },
          pollAfterSeconds: null,
          result,
        });
        return;
      }

      if (!POLLING_STATUSES.has(nextStatus)) {
        setPostState({
          entryKey,
          status: null,
          stale: false,
          error: {
            code: "UNEXPECTED_STATUS",
            message: nextStatus
              ? `Unexpected import status "${nextStatus}". Please try again.`
              : "Received an unexpected response while importing this environment.",
            cliCommand: "",
            retryable: true,
          },
          pollAfterSeconds: null,
          result,
        });
        return;
      }

      setPostState({
        entryKey,
        status: nextStatus,
        stale: Boolean(result?.stale),
        error: null,
        pollAfterSeconds:
          typeof result?.poll_after_seconds === "number"
            ? result.poll_after_seconds
            : null,
        result,
      });
    } catch (err) {
      setPostState({
        entryKey,
        status: null,
        stale: false,
        error: extractPrepareError(err),
        pollAfterSeconds: null,
        result: null,
      });
    }
  };

  return (
    <Stack
      spacing={1.25}
      data-testid="upstream-prepare-section"
      sx={{
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.md}px`,
        bgcolor: "action.hover",
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
      >
        <Stack spacing={0.5} sx={{ minWidth: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            flexWrap="wrap"
            useFlexGap
          >
            <Box
              component="span"
              data-testid="upstream-tier-badge"
              sx={{
                ...TIER_BADGE_SX,
                color: "status.neutral.fg",
                borderColor: "status.neutral.border",
                bgcolor: "status.neutral.bg",
              }}
            >
              Tier 2 · Pull-through
            </Box>
            {ecosystemLabel && (
              <Box component="span" sx={ECOSYSTEM_BADGE_SX}>
                {ecosystemLabel}
              </Box>
            )}
          </Stack>
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Imports, builds, and certifies this environment on demand so you can
            add and run it in Platform.
          </Typography>
        </Stack>

        {!isSealed && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
            <Button
              size="small"
              variant="contained"
              color="primary"
              data-testid="upstream-prepare-button"
              disabled={!canEdit || !hasHubTarget || isBusy}
              aria-busy={isBusy ? "true" : undefined}
              startIcon={
                isBusy ? (
                  <CircularProgress size={14} color="inherit" />
                ) : (
                  <Iconify
                    icon={
                      showRetry
                        ? "solar:restart-linear"
                        : "solar:import-linear"
                    }
                    width={15}
                  />
                )
              }
              onClick={handlePrepareClick}
              sx={{ flexShrink: 0 }}
            >
              {isBusy
                ? "Importing…"
                : showRetry
                  ? "Retry import"
                  : "Import to Platform"}
            </Button>
          </ViewerLock>
        )}
      </Stack>

      {isPolling && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          role="status"
          data-testid="upstream-prepare-progress"
          sx={{
            px: 1.25,
            py: 0.75,
            borderRadius: `${dsRadius.sm ?? 6}px`,
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          <CircularProgress size={14} />
          <Typography sx={{ ...T12, color: "text.primary" }}>
            {statusProgressCopy(effectiveStatus)}
          </Typography>
        </Stack>
      )}

      {effectiveStale && !isSealed && !effectiveError && (
        <Alert severity="warning" data-testid="upstream-prepare-stale">
          <Typography sx={{ ...T12 }}>
            Taking longer than usual — click Retry import to check or restart.
          </Typography>
        </Alert>
      )}

      {isSealed && (
        <Alert severity="success" data-testid="upstream-prepare-sealed">
          <Typography sx={{ ...T13 }}>
            Environment is sealed and ready — you can now add it to your
            environments and use it with your agent.
          </Typography>
        </Alert>
      )}

      {effectiveError && (
        <Alert severity="error" data-testid="upstream-prepare-error">
          <Stack spacing={1}>
            <Typography sx={{ ...T12, overflowWrap: "anywhere" }}>
              {effectiveError.message}
            </Typography>
            {effectiveError.cliCommand && (
              <CopyCommandBlock command={effectiveError.cliCommand} />
            )}
          </Stack>
        </Alert>
      )}
    </Stack>
  );
}

UpstreamPrepareAction.propTypes = {
  entry: PropTypes.shape({
    entry_key: PropTypes.string,
    name: PropTypes.string,
    hub_ref: PropTypes.string,
    hub_handle: PropTypes.string,
    hub_name: PropTypes.string,
    hub_version: PropTypes.string,
    upstream_ecosystem: PropTypes.string,
    upstream_tier: PropTypes.number,
    upstream_state: PropTypes.string,
    primary_action: PropTypes.string,
    acquisition: PropTypes.shape({
      kind: PropTypes.string,
      id: PropTypes.string,
      state: PropTypes.string,
      started_at: PropTypes.string,
      error_code: PropTypes.string,
      error_message: PropTypes.string,
      stale: PropTypes.bool,
      poll_after_seconds: PropTypes.number,
    }),
    byo_only: PropTypes.bool,
    can_prepare: PropTypes.bool,
    upstream_byo_cli_command: PropTypes.string,
    upstream_url: PropTypes.string,
    license_spdx: PropTypes.string,
  }),
  canEdit: PropTypes.bool,
  onPrepared: PropTypes.func,
  onPreparingChange: PropTypes.func,
  pollIntervalMs: PropTypes.number,
};
