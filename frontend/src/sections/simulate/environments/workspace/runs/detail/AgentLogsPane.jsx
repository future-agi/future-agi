import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import {
  CopyDebugDetailsButton,
  LogExcerpt,
  LogViewer,
} from "src/sections/simulate/components/logs";

const HOST_NOTE = {
  platform: (h) => `Its own logs stay in ${h.label}.`,
  endpoint: (h) => `Its own logs stay on ${h.label}.`,
  builtin: () => "It runs on our model, so there are no agent logs.",
};

/**
 * The trial's slice of the run sandbox's log. Trials are processes inside the
 * run's one sandbox, not sandboxes of their own. `infraFailed` leads with the
 * failing step's excerpt.
 */
export default function AgentLogsPane({
  trialLog,
  focusLineId,
  padded = true,
  infraFailed = false,
  loading = false,
  error = null,
  onDownload,
  onLoadMore = null,
  loadingMore = false,
  onRetry = null,
  retrying = false,
}) {
  const host = trialLog?.host || null;
  const note = host ? HOST_NOTE[host.kind]?.(host) : null;
  const world =
    (typeof trialLog?.span === "object" ? trialLog.span?.world : null) ||
    Object.values(trialLog?.trialSpans || {})[0]?.world ||
    (trialLog?.steps || [])
      .flatMap((step) => step.lines || [])
      .find((line) => line?.world)?.world ||
    null;
  const headerParts = [
    world ? `world ${world}` : null,
    note || null,
  ].filter(Boolean);

  return (
    <Stack spacing={1.25} sx={{ p: padded ? 2 : 0 }}>
      {(headerParts.length > 0 || Boolean(trialLog?.sandbox?.id)) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          {headerParts.length > 0 ? (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {headerParts.join(" · ")}
            </Typography>
          ) : (
            <span />
          )}
          {Boolean(trialLog?.sandbox?.id) && (
            <CopyDebugDetailsButton id={trialLog.sandbox.id} />
          )}
        </Stack>
      )}
      {infraFailed && trialLog && <LogExcerpt log={trialLog} />}
      <LogViewer
        log={trialLog}
        hideFacts
        compact
        focusLineId={focusLineId}
        loading={loading}
        error={error}
        maxHeight="calc(100vh - 260px)"
        emptyText="No lines for this trial yet."
        onDownload={onDownload}
        onLoadMore={onLoadMore}
        loadingMore={loadingMore}
        onRetry={onRetry}
        retrying={retrying}
      />
    </Stack>
  );
}

AgentLogsPane.propTypes = {
  trialLog: PropTypes.object,
  focusLineId: PropTypes.string,
  padded: PropTypes.bool,
  infraFailed: PropTypes.bool,
  loading: PropTypes.bool,
  error: PropTypes.any,
  onDownload: PropTypes.func,
  onLoadMore: PropTypes.func,
  loadingMore: PropTypes.bool,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
};
