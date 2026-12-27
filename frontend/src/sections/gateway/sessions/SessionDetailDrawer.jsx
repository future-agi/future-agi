import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  DetailRow,
  DetailSection,
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayStatusChip,
} from "../components/frame";
import MetricStrip from "src/components/metric-strip";
import CostTotal from "../components/CostTotal";
import { GatewayIcon } from "../shell/gateway-icons";
import EventTime from "../components/EventTime";
import { formatMs, statusOf } from "../logs/logStatus";
import { deniedToolOf } from "../logs/enforcement";
import {
  EMPTY,
  NO_PRICE,
  formatCost,
  formatDuration,
  isUnpriced,
} from "../utils/formatters";
import { cleanCost } from "../utils/costNoise";
import { providerLabel } from "../utils/providerLabel";
import { useSessionDetail, useSessionRequests } from "./hooks/useSessions";
import CopyReference from "../logs/CopyReference";
import { sessionStartedAt, sessionStatus, sessionTitle } from "./sessionStatus";

// One session: its numbers, its metadata and its requests in order, each
// request opening in Logs (?log=<id>, the request drawer), and the whole
// session one click from Logs filtered by its id.

const logsHref = (params) =>
  `${paths.dashboard.gateway.logs}?${new URLSearchParams(params).toString()}`;

function RequestItem({ request, first }) {
  const status = statusOf(request);
  return (
    <Box
      component="li"
      sx={{ borderTop: first ? 0 : "1px solid", borderColor: "divider" }}
    >
      <Link
        component={RouterLink}
        href={logsHref({ log: request.id })}
        underline="none"
        color="inherit"
        sx={{
          display: "grid",
          gridTemplateColumns: "auto minmax(0, 1fr)",
          columnGap: 1.25,
          alignItems: "center",
          px: 1,
          py: 0.75,
          borderRadius: 0.5,
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <GatewayStatusChip
          tone={status.tone}
          label={status.label}
          showIcon={false}
        />
        <Box sx={{ minWidth: 0 }}>
          <Typography typography="s2" noWrap>
            {/* A denied tool call has no model: the MCP tool it refused. */}
            {request.model || deniedToolOf(request) || EMPTY}
            <Box component="span" sx={{ color: "text.secondary" }}>
              {request.provider
                ? ` · ${providerLabel(request.provider, request.billing_mode)}`
                : ""}
            </Box>
          </Typography>
          <Typography typography="s3" color="text.secondary" noWrap>
            <EventTime value={request.started_at} />
            {` · ${[
              formatDuration(request.latency_ms),
              `${Number(request.total_tokens ?? 0).toLocaleString()} tokens`,
              isUnpriced(request)
                ? NO_PRICE
                : formatCost(cleanCost(request.cost)),
            ].join(" · ")}`}
          </Typography>
        </Box>
      </Link>
    </Box>
  );
}

RequestItem.propTypes = {
  request: PropTypes.object.isRequired,
  first: PropTypes.bool,
};

// A cold refetch clears React Query's error while it is pending. Keep this
// control mounted and busy until its own refetch settles, independently of
// the other query. Cached data stays in the query, not a second local cache.
function QueryRecovery({ query, part, hasData }) {
  const [retrying, setRetrying] = useState(false);
  const busy = retrying || Boolean(query.isFetching);
  if (!query.error && !retrying) return null;
  const details = part === "details";
  const status = query.error?.statusCode ?? query.error?.response?.status;
  const notFound = details && !hasData && status === 404;
  const title = hasData
    ? `${details ? "Session details" : "Requests"} may be stale`
    : notFound
      ? "Session not found"
      : `${details ? "Session details" : "Requests"} could not be loaded`;

  const retry = async () => {
    if (busy) return;
    setRetrying(true);
    try {
      await query.refetch();
    } catch {
      // The query owns the error state; a failed retry must not escape the UI.
    } finally {
      setRetrying(false);
    }
  };

  return (
    <Alert
      severity="warning"
      sx={{ mb: 1 }}
      action={
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          disabled={busy}
          aria-busy={busy}
          aria-label={`Try again loading ${part}`}
          onClick={retry}
        >
          Try again
        </Button>
      }
    >
      <AlertTitle>{title}</AlertTitle>
      {hasData
        ? "Showing the last loaded response, not a confirmed current result."
        : notFound
          ? "The API could not find this session."
          : "Try this read again without reloading the other part of the session."}
    </Alert>
  );
}

QueryRecovery.propTypes = {
  query: PropTypes.object.isRequired,
  part: PropTypes.oneOf(["details", "requests"]).isRequired,
  hasData: PropTypes.bool.isRequired,
};

export default function SessionDetailDrawer({
  sessionId,
  open,
  onClose,
  onCopyLink,
}) {
  const detail = useSessionDetail(open ? sessionId : null);
  const requests = useSessionRequests(open ? sessionId : null);
  const session = detail.data;
  const stats = session?.stats || {};
  const metadata =
    session?.metadata && typeof session.metadata === "object"
      ? session.metadata
      : {};
  const rows = Array.isArray(requests.data)
    ? [...requests.data].sort(
        (a, b) => Date.parse(a.started_at || 0) - Date.parse(b.started_at || 0),
      )
    : [];
  const partialRequests =
    rows.length > 0 &&
    (Number(stats.request_count) > rows.length || rows.length >= 100);
  const status = sessionStatus(
    session?.status,
    session?.closed_reason,
    session?.idle_timeout_seconds,
  );

  return (
    <GatewayDetailDrawer
      open={open}
      onClose={onClose}
      // The id is not content (1122 ruling, A6): it is behind Copy session
      // reference, and a session that is only its id reads Unnamed session.
      title={session ? sessionTitle(session) : "Session"}
      width={640}
      actions={
        <>
          {sessionId && onCopyLink && (
            <Button variant="outlined" onClick={onCopyLink}>
              Copy session link
            </Button>
          )}
          {session?.session_id && (
            <CopyReference value={session.session_id} noun="session" />
          )}
          {session && (
            <Button
              component={RouterLink}
              href={logsHref({ session_id: session.session_id })}
              variant="outlined"
              startIcon={<GatewayIcon name="logs" size={16} />}
            >
              Open in Logs
            </Button>
          )}
        </>
      }
    >
      <Stack spacing={2}>
        <QueryRecovery
          key={`details-${sessionId}`}
          query={detail}
          part="details"
          hasData={Boolean(session)}
        />
        {detail.isLoading && !session && (
          <Stack spacing={1} aria-busy="true">
            <Skeleton variant="rounded" height={64} />
            <Skeleton variant="rounded" height={160} />
          </Stack>
        )}
        {!detail.isLoading && !session && !detail.error && (
          <GatewayEmptyState
            icon="sessions"
            title="Session details are unavailable"
            description="No session details were returned. This does not confirm that the session was deleted."
          />
        )}
        {session && (
          <Stack spacing={2}>
            <Box role="group" aria-label="Session summary">
              <MetricStrip
                size="sm"
                wrap
                items={[
                  {
                    key: "status",
                    label: "Status",
                    value: (
                      <Box
                        component="span"
                        title={status.detail || undefined}
                        sx={{ display: "inline-flex" }}
                      >
                        <GatewayStatusChip
                          tone={status.tone}
                          label={status.label}
                          showIcon={false}
                        />
                      </Box>
                    ),
                  },
                  {
                    key: "requests",
                    label: "Requests",
                    value: Number(stats.request_count ?? 0).toLocaleString(),
                  },
                  {
                    key: "tokens",
                    label: "Tokens",
                    value: Number(stats.total_tokens ?? 0).toLocaleString(),
                  },
                  {
                    key: "cost",
                    label: "Cost",
                    value: (
                      <CostTotal
                        value={cleanCost(stats.total_cost)}
                        unpriced={stats.unpriced_request_count}
                        requests={stats.request_count}
                      />
                    ),
                  },
                  {
                    key: "latency",
                    label: "Avg latency",
                    value: formatMs(stats.avg_latency_ms),
                  },
                  {
                    key: "started",
                    label: "Started",
                    value: <EventTime value={sessionStartedAt(session)} />,
                  },
                  {
                    key: "last",
                    label: "Last request",
                    value: <EventTime value={session.last_request_at} />,
                  },
                ]}
              />
            </Box>

            {Object.keys(metadata).length > 0 && (
              <DetailSection title="Metadata">
                <Box>
                  {Object.entries(metadata).map(([key, value]) => (
                    <DetailRow key={key} label={key}>
                      {typeof value === "object"
                        ? JSON.stringify(value)
                        : String(value)}
                    </DetailRow>
                  ))}
                </Box>
              </DetailSection>
            )}
          </Stack>
        )}
        <Box>
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "baseline",
              mb: 0.75,
            }}
          >
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
            >
              Requests
            </Typography>
            <Typography typography="s2" color="text.secondary">
              {partialRequests
                ? "Latest requests"
                : "Oldest first; open one in Logs"}
            </Typography>
          </Box>
          {partialRequests && (
            <Alert severity="info" sx={{ mb: 1 }}>
              Showing the latest {rows.length} requests, oldest first. Open in
              Logs for the rest.
            </Alert>
          )}
          <QueryRecovery
            key={`requests-${sessionId}`}
            query={requests}
            part="requests"
            hasData={Array.isArray(requests.data)}
          />
          {requests.isLoading && !Array.isArray(requests.data) ? (
            <Stack spacing={0.5} aria-busy="true">
              {[0, 1, 2].map((i) => (
                <Skeleton key={i} variant="rounded" height={40} />
              ))}
            </Stack>
          ) : rows.length > 0 ? (
            <Box
              component="ol"
              aria-label="Requests in this session"
              sx={{
                listStyle: "none",
                m: 0,
                p: 0,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              {rows.map((request, i) => (
                <RequestItem
                  key={request.id}
                  request={request}
                  first={i === 0}
                />
              ))}
            </Box>
          ) : !requests.error && Array.isArray(requests.data) ? (
            <Typography typography="s2" color="text.secondary">
              No requests in this session yet.
            </Typography>
          ) : null}
        </Box>
      </Stack>
    </GatewayDetailDrawer>
  );
}

SessionDetailDrawer.propTypes = {
  sessionId: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onCopyLink: PropTypes.func,
};
