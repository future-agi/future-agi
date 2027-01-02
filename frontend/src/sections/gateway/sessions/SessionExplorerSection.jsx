import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useSearchParams } from "react-router-dom";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { getErrorMessage } from "../../settings/integrations/utils";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
} from "../components/frame";
import EventTime from "../components/EventTime";
import CopyReference from "../logs/CopyReference";
import { EVENT_TIME_CELL_STYLE, formatEventTime } from "../utils/eventTime";
import SegmentedFilter from "../components/SegmentedFilter";
import Iconify from "src/components/iconify";
import { TablePaginationCustom } from "src/components/table";
import { ROW_HEIGHT } from "src/theme/sizes";
import { formatMs } from "../logs/logStatus";
import { EMPTY, costTotal } from "../utils/formatters";
import { cleanCost } from "../utils/costNoise";
import {
  SESSIONS_PAGE_SIZE,
  useCloseSession,
  useSessions,
} from "./hooks/useSessions";
import ConfirmDialog from "../components/ConfirmDialog";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { cardMenuAnchor } from "../components/StackedRowCards";
import WhyDisabled from "../components/WhyDisabled";
import { useWorkspaceWrite } from "../hooks/useWorkspaceWrite";
import SessionDetailDrawer from "./SessionDetailDrawer";
import SessionCards from "./SessionCards";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import { readSessionQuery, updateSessionQuery } from "./queryState";
import {
  ownName,
  sessionStartedAt,
  sessionStatus,
  sessionStatusHelp,
  shortReference,
  UNNAMED_SESSION,
} from "./sessionStatus";

const STATE_KEY = "gateway-sessions";

// Sessions: conversations the gateway grouped by the x-agentcc-session-id
// header, with each one's requests, tokens, cost and latency. Status and
// search filter on the server; the API pages, so the page reads 100 at a
// time and says how many there are. A row opens the session's requests.

const STATUS_OPTIONS = [
  { value: "", label: "All" },
  { value: "active", label: "Active" },
  { value: "closed", label: "Closed" },
];

function Clipped({ value, secondary, title }) {
  return (
    <Box
      component="span"
      title={title || (typeof value === "string" ? value : undefined)}
      sx={{
        display: "block",
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
        fontVariantNumeric: "tabular-nums",
        ...(secondary && { color: "text.secondary" }),
      }}
    >
      {value === "" || value == null ? EMPTY : value}
    </Box>
  );
}

Clipped.propTypes = {
  value: PropTypes.node,
  secondary: PropTypes.bool,
  title: PropTypes.string,
};

// A session's cost in a grid cell, from its stats' unpriced request count.
const sessionCost = (value, session) =>
  costTotal(cleanCost(value), {
    unpriced: session?.stats?.unpriced_request_count,
    requests: session?.stats?.request_count,
    cell: true,
  });

// The row menu, as on the Keys grid. An active session can be closed. An
// idle one reads Closed but opens again on its next request, so it can be
// closed for good. Either way the session is closed by a user, which stays
// closed (Closed for good), so each asks first, naming the session. One a
// user closed has nothing to close. The gateway keeps logging requests that
// send its id under it. Closing writes to the workspace (useWorkspaceWrite):
// for a role that cannot, the menu still says what closing does, and the item
// is disabled and names the roles that can.
const STAYS_CLOSED =
  "It stays closed when a request with this session id arrives. Those requests are still logged under it.";
const CLOSE_CONFIRM_MESSAGE =
  "This is permanent. The session stays closed even if new requests use its id.";
// The confirm and its snackbars name the session by its name; one without a
// name reads as "this unnamed session", and the confirm says which one
// (closeFacts). The id stays behind Copy session reference, never on screen
// (A6).
function closeThing(session) {
  const name = ownName(session);
  return name ? `session "${name}"` : "this unnamed session";
}

// Which unnamed session the confirm closes, as its row shows it.
function closeFacts(session) {
  const requests = Number(session.stats?.request_count ?? 0);
  return [
    shortReference(session),
    `Started ${formatEventTime(sessionStartedAt(session), { showDate: true })}`,
    `${requests.toLocaleString()} ${requests === 1 ? "request" : "requests"}`,
  ].join(" · ");
}
const CLOSE_ITEM = {
  active: {
    primary: "Close session",
    secondary: STAYS_CLOSED,
    title: (session) => `Close ${closeThing(session)}?`,
  },
  idle: {
    primary: "Close for good",
    secondary: STAYS_CLOSED,
    title: (session) => `Close ${closeThing(session)} for good?`,
  },
};

function closedMessage(session) {
  const name = ownName(session);
  return name ? `Session "${name}" closed` : "Session closed";
}

function closeFailedMessage(session) {
  const name = ownName(session);
  return name
    ? `Session "${name}" could not be closed. Try again.`
    : "The session could not be closed. Try again.";
}

/** The close the row menu offers for a session, or null when none. */
function closeItem(session) {
  if (!session) return null;
  if (session.status === "active") return CLOSE_ITEM.active;
  return session.closed_reason === "idle" ? CLOSE_ITEM.idle : null;
}

function SessionActions({ session, onClose, busy, canWrite, disabledReason }) {
  const [anchor, setAnchor] = useState(null);
  // A session that cannot be closed keeps the menu, with the item disabled.
  const item = closeItem(session) || CLOSE_ITEM.active;
  const closable = Boolean(closeItem(session));
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <IconButton
        size="small"
        aria-label={`Actions for session ${session.session_id}`}
        aria-haspopup="menu"
        onClick={(event) => {
          event.stopPropagation();
          setAnchor(event.currentTarget);
        }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={cardMenuAnchor(anchor)}
        open={Boolean(anchor)}
        onClose={(event) => {
          event?.stopPropagation?.();
          setAnchor(null);
        }}
        onClick={(event) => event.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <WhyDisabled reason={canWrite ? null : disabledReason} display="block">
          <MenuItem
            disabled={busy || !canWrite || !closable}
            onClick={(event) => {
              event.stopPropagation();
              if (!canWrite) return;
              setAnchor(null);
              onClose(session);
            }}
            sx={{ maxWidth: 320, whiteSpace: "normal" }}
          >
            <ListItemIcon>
              <Iconify icon="solar:close-circle-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary={item.primary}
              secondary={item.secondary}
              secondaryTypographyProps={{ typography: "s2" }}
            />
          </MenuItem>
        </WhyDisabled>
      </Menu>
    </Box>
  );
}

SessionActions.propTypes = {
  session: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  canWrite: PropTypes.bool.isRequired,
  disabledReason: PropTypes.string,
};

export default function SessionExplorerSection() {
  const { canWrite, disabledReason } = useWorkspaceWrite();
  const { gatewayId } = useGatewayContext();
  const gatewayConfig = useGatewayConfig(gatewayId);
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const {
    status,
    search,
    page,
    session: openId,
  } = readSessionQuery(searchParams);
  const updateQuery = (patch, replace = true) =>
    setSearchParams((current) => updateSessionQuery(current, patch), {
      replace,
    });

  const copySessionLink = async () => {
    const query = updateSessionQuery(searchParams, { session: openId });
    const href = new URL(
      `${location.pathname}?${query.toString()}${location.hash}`,
      window.location.origin,
    ).href;
    try {
      await navigator.clipboard.writeText(href);
      enqueueSnackbar("Session link copied", { variant: "success" });
    } catch {
      enqueueSnackbar("Session link could not be copied", {
        variant: "error",
      });
    }
  };

  const { data, isLoading, error, refetch } = useSessions({
    status,
    search: search.trim(),
    page,
  });
  const closeSession = useCloseSession();
  const stacked = useCardLayout();
  // The session a row menu asked to close, until the user confirms.
  const [closeTarget, setCloseTarget] = useState(null);
  const [closeError, setCloseError] = useState("");
  const closeTargetItem = closeItem(closeTarget);

  const sessions = useMemo(() => data?.results ?? [], [data]);
  // Every row carries the same timeout (a Django setting).
  const idleTimeout = sessions[0]?.idle_timeout_seconds;
  const total = data?.count ?? 0;
  const pages = Math.max(1, Math.ceil(total / SESSIONS_PAGE_SIZE));
  const filtered = Boolean(status || search.trim());

  const close = useCallback(
    (session) => {
      setCloseError("");
      closeSession.mutate(session.id, {
        onSuccess: () =>
          enqueueSnackbar(closedMessage(session), {
            variant: "success",
          }),
        onError: (err) => {
          const fallback = closeFailedMessage(session);
          setCloseError(
            getInlineActionErrorMessage(err, fallback, {
              allowPermissionDenied: true,
            }),
          );
          enqueueSnackbar(getErrorMessage(err, fallback) || fallback, {
            variant: "error",
          });
        },
      });
    },
    [closeSession],
  );

  // Each minimum is to hold its header: the label, 32 px of padding and,
  // sortable, the 24 px sort arrow (GatewayGrid draws no menu button), and
  // Status its widest chip; shown by default they add up to 1,096 px of the
  // 1,144 px pane at 1440 (sessions/SessionExplorerSection.r6b.test.jsx). The label widths
  // are computed from Inter's advance widths, not browser-measured.
  const columns = useMemo(
    () => [
      {
        // The session's own name; an auto-created one has only its id and
        // reads "Unnamed session" with the ends of its id, so rows can be
        // told apart. The id itself is behind Copy session reference (1122
        // ruling, A6). In a narrow column the words give way first.
        colId: "session",
        headerName: "Session",
        minWidth: 200,
        flex: 1.6,
        valueGetter: ({ data: s }) => ownName(s),
        cellRenderer: ({ data: s, value }) => (
          <Stack
            direction="row"
            spacing={0.5}
            alignItems="center"
            sx={{ height: 1, minWidth: 0 }}
          >
            <Box sx={{ minWidth: 0, flex: "0 1 auto" }}>
              <Clipped value={value || UNNAMED_SESSION} secondary={!value} />
            </Box>
            {shortReference(s) && (
              <Box sx={{ flexShrink: 0 }}>
                <Clipped value={shortReference(s)} title={s.session_id} />
              </Box>
            )}
            <Box sx={{ flexShrink: 0 }}>
              <CopyReference
                value={s.session_id}
                noun="session"
                compact
                sayValue={Boolean(shortReference(s))}
              />
            </Box>
          </Stack>
        ),
      },
      {
        colId: "status",
        headerName: "Status",
        headerTooltip: sessionStatusHelp(idleTimeout),
        // Holds the widest status chip, Closed for good, whole.
        minWidth: 136,
        flex: 0.6,
        valueGetter: ({ data: s }) =>
          sessionStatus(s.status, s.closed_reason).label,
        cellRenderer: ({ data: s }) => {
          const st = sessionStatus(
            s.status,
            s.closed_reason,
            s.idle_timeout_seconds,
          );
          return (
            <Box
              component="span"
              title={st.detail || undefined}
              sx={{ display: "inline-flex", alignItems: "center" }}
            >
              <GatewayStatusChip
                tone={st.tone}
                label={st.label}
                showIcon={false}
              />
            </Box>
          );
        },
      },
      {
        // When the session last saw a request: what Active and an idle close
        // are read from.
        colId: "lastRequest",
        headerName: "Last request",
        minWidth: 156,
        flex: 1,
        valueGetter: ({ data: s }) => s.last_request_at || null,
        cellStyle: EVENT_TIME_CELL_STYLE,
        cellRenderer: ({ value }) => (
          <Box component="span" sx={{ color: "text.secondary" }}>
            <EventTime value={value} />
          </Box>
        ),
      },
      {
        colId: "requests",
        headerName: "Requests",
        minWidth: 124,
        flex: 0.6,
        valueGetter: ({ data: s }) => s.stats?.request_count ?? 0,
        cellRenderer: ({ value }) => (
          <Clipped value={Number(value).toLocaleString()} />
        ),
      },
      {
        colId: "tokens",
        headerName: "Tokens",
        minWidth: 112,
        flex: 0.6,
        // One choice away in Choose Columns: with it the grid would not fit
        // the 1,144 px pane at 1440 px.
        hide: true,
        valueGetter: ({ data: s }) => s.stats?.total_tokens ?? 0,
        cellRenderer: ({ value }) => (
          <Clipped value={Number(value).toLocaleString()} />
        ),
      },
      {
        colId: "cost",
        headerName: "Cost",
        minWidth: 120,
        flex: 0.6,
        // No cost recorded is unknown, not free; so is the cost of requests
        // the gateway found no price for (stored at 0): unknown when none
        // had one, a floor when some had none.
        valueGetter: ({ data: s }) => {
          const cost = s.stats?.total_cost;
          if (cost == null || cost === "") return null;
          return sessionCost(cost, s).unknown ? null : Number(cost);
        },
        cellRenderer: ({ data: s }) => {
          // Read from the row: an unknown cost's sort value is null.
          const { text, title } = sessionCost(s.stats?.total_cost, s);
          return <Clipped value={text} title={title ?? undefined} />;
        },
      },
      {
        colId: "latency",
        headerName: "Avg latency",
        minWidth: 140,
        flex: 0.7,
        valueGetter: ({ data: s }) => s.stats?.avg_latency_ms ?? null,
        cellRenderer: ({ value }) => <Clipped value={formatMs(value)} />,
      },
      {
        // When the session started: its first request. created_at is when
        // ingestion stored the row, one time for a whole batch of sessions,
        // so it is read only for a session with no request yet. The API
        // pages by created_at (the gateway sees a session's first request
        // within one ingestion batch), and the rows sort by this. The colId
        // stays "created" so saved layouts keep this column's width and sort.
        colId: "created",
        headerName: "Started",
        minWidth: 156,
        flex: 1,
        sort: "desc",
        valueGetter: ({ data: s }) => sessionStartedAt(s),
        cellStyle: EVENT_TIME_CELL_STYLE,
        cellRenderer: ({ value }) => (
          <Box component="span" sx={{ color: "text.secondary" }}>
            <EventTime value={value} />
          </Box>
        ),
      },
      {
        colId: "actions",
        headerName: "",
        width: 64,
        minWidth: 64,
        maxWidth: 64,
        flex: 0,
        sortable: false,
        resizable: false,
        // Not pinned: the grid fits the pane at 1440, so the row menu is
        // the last column and never covers Started.
        valueGetter: ({ data: s }) => s.id,
        cellRenderer: ({ data: s }) => (
          <SessionActions
            session={s}
            onClose={setCloseTarget}
            busy={closeSession.isPending}
            canWrite={canWrite}
            disabledReason={disabledReason}
          />
        ),
      },
    ],
    [canWrite, closeSession.isPending, disabledReason, idleTimeout],
  );

  // Filter edits replace the current list entry; opening a row pushes one
  // entry so Back returns to exactly this investigation without its drawer.
  const onFilter = (field) => (value) =>
    updateQuery({ [field]: value, page: 1 });

  return (
    <GatewayPageFrame
      title="Sessions"
      testId="gateway-sessions"
      description="Conversations the gateway grouped by session id, with their requests, tokens, cost and latency."
    >
      <GatewayFilterBar
        search={search}
        onSearchChange={onFilter("search")}
        searchPlaceholder="Search sessions by id or name"
        actions={
          !error && !isLoading ? (
            <Typography typography="s2" color="text.secondary">
              {`${sessions.length.toLocaleString()} of ${total.toLocaleString()} sessions`}
            </Typography>
          ) : null
        }
      >
        <SegmentedFilter
          value={status}
          options={STATUS_OPTIONS}
          onChange={onFilter("status")}
          aria-label="Status"
        />
      </GatewayFilterBar>

      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        sx={{ mb: 2 }}
      />
      {closeError && (
        <Alert severity="error" aria-label="Session close failed">
          {closeError}
        </Alert>
      )}
      {error ? (
        <GatewayEmptyState
          variant="error"
          icon="alertCircle"
          title="Sessions could not be loaded"
          description={error.message || "The gateway API did not answer."}
          actionLabel="Try again"
          onAction={() => refetch()}
        />
      ) : stacked && isLoading ? (
        <StackedCardsSkeleton />
      ) : stacked && !isLoading && sessions.length > 0 ? (
        <SessionCards
          rows={sessions}
          onOpen={(s) => updateQuery({ session: s.id }, false)}
          costOf={(s) => sessionCost(s.stats?.total_cost, s).text}
          renderAction={(s) => (
            <SessionActions
              session={s}
              onClose={setCloseTarget}
              busy={closeSession.isPending}
              canWrite={canWrite}
              disabledReason={disabledReason}
            />
          )}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : sessions}
          loading={isLoading}
          columnDefs={columns}
          stateKey={STATE_KEY}
          getRowId={(params) => params.data.id}
          onRowClicked={(event) => {
            if (event.event?.target?.closest?.("button")) return;
            updateQuery({ session: event.data.id }, false);
          }}
          rowStyle={{ cursor: "pointer" }}
          rowHeight={ROW_HEIGHT.default}
          emptyState={
            filtered
              ? {
                  variant: "no-results",
                  title: "No matching sessions",
                  description: "No session matches this status and search.",
                  actionLabel: "Clear filters",
                  onAction: () =>
                    updateQuery({ status: "", search: "", page: 1 }),
                }
              : {
                  icon: "sessions",
                  title: "No sessions yet",
                  description:
                    "Requests that send an x-agentcc-session-id header are grouped here, one row per conversation.",
                }
          }
        />
      )}

      {!error && pages > 1 && (
        <TablePaginationCustom
          count={total}
          page={page - 1}
          rowsPerPage={SESSIONS_PAGE_SIZE}
          rowsPerPageOptions={[SESSIONS_PAGE_SIZE]}
          onPageChange={(_event, next) => updateQuery({ page: next + 1 })}
        />
      )}

      <SessionDetailDrawer
        sessionId={openId}
        open={Boolean(openId)}
        onClose={() => updateQuery({ session: null })}
        onCopyLink={copySessionLink}
      />

      <ConfirmDialog
        open={Boolean(closeTargetItem)}
        onClose={() => setCloseTarget(null)}
        title={
          closeTargetItem ? closeTargetItem.title(closeTarget) : "Close session"
        }
        message={CLOSE_CONFIRM_MESSAGE}
        showClose
        confirmLabel={closeTargetItem?.primary || "Close session"}
        confirmColor="error"
        isLoading={closeSession.isPending}
        onConfirm={() => {
          const target = closeTarget;
          setCloseTarget(null);
          close(target);
        }}
      >
        {closeTarget && !ownName(closeTarget) && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ mt: 1 }}
          >
            <Typography typography="s2" title={closeTarget.session_id}>
              {closeFacts(closeTarget)}
            </Typography>
            <CopyReference
              value={closeTarget.session_id}
              noun="session"
              compact
              sayValue
            />
          </Stack>
        )}
      </ConfirmDialog>
    </GatewayPageFrame>
  );
}
