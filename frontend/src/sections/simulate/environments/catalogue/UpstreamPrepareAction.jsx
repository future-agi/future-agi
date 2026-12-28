import PropTypes from "prop-types";
import { useCallback, useEffect, useRef, useState } from "react";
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
import { usePrepareEnvHubUpstreamEntry } from "src/api/env-hub/registry";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { dsRadius } from "src/theme/ds-tokens";
import ViewerLock from "../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { T12, T13 } from "../buildDrawer/drawerStyles";
import { FALLBACK_LABELS } from "./catalogueParams";

const DEFAULT_POLL_SECONDS = 4;
const MIN_POLL_SECONDS = 2;
const MAX_POLL_SECONDS = 30;
const DEFAULT_POLL_INTERVAL_MS = DEFAULT_POLL_SECONDS * 1000;
const MAX_POLL_ATTEMPTS = 90;
const POLLING_STATUSES = new Set(["materializing", "certifying"]);
const COPY_FEEDBACK_MS = 2000;

const resolvePollDelayMs = (result, fallbackMs) => {
  const rawSeconds = result?.poll_after_seconds;
  if (typeof rawSeconds === "number" && Number.isFinite(rawSeconds)) {
    const clampedSeconds = Math.min(
      MAX_POLL_SECONDS,
      Math.max(MIN_POLL_SECONDS, rawSeconds),
    );
    return clampedSeconds * 1000;
  }
  return typeof fallbackMs === "number" &&
    Number.isFinite(fallbackMs) &&
    fallbackMs > 0
    ? fallbackMs
    : DEFAULT_POLL_INTERVAL_MS;
};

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
  const statusCode = err?.response?.status ?? err?.statusCode ?? payload?.statusCode;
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
    };
  }
  if (statusCode === 410 || code === "UPSTREAM_GONE") {
    return {
      code: "UPSTREAM_GONE",
      message:
        payload?.message ||
        "This upstream environment has been removed or tombstoned and is no longer available.",
      cliCommand: "",
    };
  }
  if (statusCode === 422 || code === "NOT_CERTIFIABLE") {
    return {
      code: "NOT_CERTIFIABLE",
      message:
        payload?.message ||
        "This upstream environment failed certification and cannot be sealed for Platform runs.",
      cliCommand: "",
    };
  }
  return {
    code: code || "PREPARE_FAILED",
    message: errorMessage(err, "Couldn't prepare this environment right now."),
    cliCommand,
  };
};

const statusProgressCopy = (status) => {
  if (status === "certifying") {
    return "Certifying environment package and test suite…";
  }
  return "Materializing upstream environment in isolated sandbox…";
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
 */
export default function UpstreamPrepareAction({
  entry,
  canEdit = true,
  onPrepared = null,
  pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
}) {
  const prepareMutation = usePrepareEnvHubUpstreamEntry();
  const [prepareStatus, setPrepareStatus] = useState(null);
  const [prepareError, setPrepareError] = useState(null);
  const pollTimerRef = useRef(null);
  const mountedRef = useRef(true);
  const activeRunIdRef = useRef(0);

  const entryKey = entry?.entry_key || "";

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeRunIdRef.current += 1;
      clearPollTimer();
    };
  }, [clearPollTimer]);

  useEffect(() => {
    activeRunIdRef.current += 1;
    clearPollTimer();
    setPrepareStatus(null);
    setPrepareError(null);
  }, [entryKey, clearPollTimer]);

  const ecosystemLabel = entry?.upstream_ecosystem
    ? FALLBACK_LABELS.ecosystem?.[entry.upstream_ecosystem] ||
      entry.upstream_ecosystem
    : null;

  const isByo = Boolean(entry?.byo_only);
  const isPreparable = Boolean(entry?.can_prepare && !isByo);

  const runPrepareRequest = useCallback(
    async (runId, attempt = 1) => {
      if (!entry?.hub_handle || !entry?.hub_name) return;
      try {
        const result = await prepareMutation.mutateAsync({
          handle: entry.hub_handle,
          name: entry.hub_name,
          version: entry.hub_version || undefined,
        });
        if (!mountedRef.current || activeRunIdRef.current !== runId) return;

        const nextStatus =
          typeof result?.status === "string" ? result.status : "";

        if (nextStatus === "sealed") {
          clearPollTimer();
          setPrepareStatus("sealed");
          setPrepareError(null);
          onPrepared?.(result);
          return;
        }

        if (!POLLING_STATUSES.has(nextStatus)) {
          clearPollTimer();
          setPrepareStatus(null);
          setPrepareError({
            code: "UNEXPECTED_STATUS",
            message: nextStatus
              ? `Unexpected preparation status "${nextStatus}". Please try again.`
              : "Received an unexpected response while preparing this environment.",
            cliCommand: "",
          });
          return;
        }

        if (attempt >= MAX_POLL_ATTEMPTS) {
          clearPollTimer();
          setPrepareStatus(null);
          setPrepareError({
            code: "PREPARE_TIMEOUT",
            message: "Still preparing — click Retry to check status.",
            cliCommand: "",
            retryable: true,
          });
          return;
        }

        setPrepareStatus(nextStatus);
        setPrepareError(null);

        const delayMs = resolvePollDelayMs(result, pollIntervalMs);
        clearPollTimer();
        pollTimerRef.current = setTimeout(() => {
          if (!mountedRef.current || activeRunIdRef.current !== runId) return;
          runPrepareRequest(runId, attempt + 1);
        }, delayMs);
      } catch (err) {
        if (!mountedRef.current || activeRunIdRef.current !== runId) return;
        clearPollTimer();
        setPrepareStatus(null);
        setPrepareError(extractPrepareError(err));
      }
    },
    [
      clearPollTimer,
      entry?.hub_handle,
      entry?.hub_name,
      entry?.hub_version,
      onPrepared,
      pollIntervalMs,
      prepareMutation,
    ],
  );

  if (!entry || (!isByo && !isPreparable)) {
    return null;
  }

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

  const isPolling =
    prepareStatus === "materializing" || prepareStatus === "certifying";
  const isBusy = prepareMutation.isPending || isPolling;
  const isSealed = prepareStatus === "sealed";
  const hasHubTarget = Boolean(entry.hub_handle && entry.hub_name);

  const handlePrepareClick = () => {
    if (!canEdit || !hasHubTarget || isBusy) return;
    setPrepareError(null);
    setPrepareStatus("materializing");
    activeRunIdRef.current += 1;
    const runId = activeRunIdRef.current;
    runPrepareRequest(runId, 1);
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
            Pulls, builds, and certifies this upstream environment on demand so
            you can fork or run it in Platform.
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
                  <Iconify icon="solar:play-circle-linear" width={15} />
                )
              }
              onClick={handlePrepareClick}
              sx={{ flexShrink: 0 }}
            >
              {isBusy
                ? "Preparing…"
                : prepareError?.retryable
                  ? "Retry"
                  : "Prepare for Platform"}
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
            {statusProgressCopy(prepareStatus)}
          </Typography>
        </Stack>
      )}

      {isSealed && (
        <Alert severity="success" data-testid="upstream-prepare-sealed">
          <Typography sx={{ ...T13 }}>
            Environment is sealed and ready — you can now fork or use it in
            Platform.
          </Typography>
        </Alert>
      )}

      {prepareError && (
        <Alert severity="error" data-testid="upstream-prepare-error">
          <Stack spacing={1}>
            <Typography sx={{ ...T12, overflowWrap: "anywhere" }}>
              {prepareError.message}
            </Typography>
            {prepareError.cliCommand && (
              <CopyCommandBlock command={prepareError.cliCommand} />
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
    byo_only: PropTypes.bool,
    can_prepare: PropTypes.bool,
    upstream_byo_cli_command: PropTypes.string,
    upstream_url: PropTypes.string,
    license_spdx: PropTypes.string,
  }),
  canEdit: PropTypes.bool,
  onPrepared: PropTypes.func,
  pollIntervalMs: PropTypes.number,
};
