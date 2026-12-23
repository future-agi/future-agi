import StatusBadge from "src/components/status-badge/StatusBadge";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import SvgColor from "src/components/svg-color";
import { isPhoneToastWidth } from "src/components/snackbar/toastPlacement";
import { CustomTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";
import { isWorkspaceRecoveryHandled } from "src/contexts/workspaceRefusalHold";
import { RESPONSE_CODES } from "src/utils/constants";
import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import { isMixedRunsRefusal } from "src/utils/mixedRunsRefusal";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
} from "../components/frame";
import {
  migrateColumnState,
  withoutWidthsAndPins,
} from "../components/frame/column-state";
import ConfirmDialog from "../components/ConfirmDialog";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import StackedRowCards from "../components/StackedRowCards";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import {
  PENDING_SAVE_TIMEOUT_MS,
  isPendingSaveTimeout,
  usePendingSave,
} from "../hooks/usePendingSave";
import { EnforcementNote } from "../settings/ui";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../shell/gateway-icons";
import FaIcon from "../providers/ui/FaIcon";
import { getErrorMessage } from "../../settings/integrations/utils";
import EventTime from "../components/EventTime";
import { EVENT_TIME_CELL_STYLE } from "../utils/eventTime";
import CreateEditWebhookDialog from "./CreateEditWebhookDialog";
import WebhookEventLog from "./WebhookEventLog";
import SendTestDialog from "./SendTestDialog";
import { webhookFieldRefusals } from "./webhookErrors";
import {
  useCreateWebhook,
  useDeleteWebhook,
  useTestWebhook,
  useUpdateWebhook,
  useWebhookEvents,
  useWebhooks,
} from "./hooks/useWebhooks";
import {
  DELIVERY_PAGE_LIMIT,
  deliveryState,
  latestDeliveryByWebhook,
  unproducedNotes,
  webhookEvent,
} from "./webhookEvents";
import { GATEWAY_MONO } from "../utils/fonts";

const ROOT = paths.dashboard.gateway.webhooks;
const DELIVERIES = `${ROOT}/delivery`;
const ROW_HEIGHT = 56;
const LOGGING_OFF_MESSAGE =
  "Request logging is off, so request, error, guardrail and budget events aren't sent. Batch completed and test events still are.";

// The user's column order, visibility and sort, kept in this browser. A
// layout saved before the row actions were pinned right is carried over
// without its widths, flex and pin, so the new ones apply and the row
// actions stay on screen.
const LAYOUT_KEY = "gateway-webhooks-v2";
const OLD_LAYOUT_KEY = "gateway-webhooks";

const STATUS_ROLE = {
  healthy: "success",
  error: "danger",
  warning: "warning",
  pending: "info",
  neutral: "neutral",
};

// AG Grid cells are block boxes; custom cells centre their content.
const Cell = ({ children }) => (
  <Box sx={{ display: "flex", alignItems: "center", height: 1, minWidth: 0 }}>
    {children}
  </Box>
);
Cell.propTypes = { children: PropTypes.node };

function NameCell({ data }) {
  return (
    <Stack
      justifyContent="center"
      sx={{ height: 1, lineHeight: 1.2, minWidth: 0 }}
    >
      <Typography typography="s1" noWrap title={data.name}>
        {data.name}
      </Typography>
      {data.description && (
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          title={data.description}
        >
          {data.description}
        </Typography>
      )}
    </Stack>
  );
}
NameCell.propTypes = { data: PropTypes.object };

// Under an http:// URL. At 1280 and 1024 px the column can be narrower than
// the badge: it ends in an ellipsis within the cell, its words on hover
// (title). The ellipsis only clips what is painted, so a screen reader still
// reads the whole text.
const HTTP_BADGE = "Unencrypted (HTTP)";

function EndpointCell({ value }) {
  return (
    <Stack
      justifyContent="center"
      alignItems="flex-start"
      gap={0.25}
      sx={{ height: 1, minWidth: 0 }}
    >
      <Typography
        typography="s2"
        noWrap
        title={value}
        sx={{ fontFamily: GATEWAY_MONO, maxWidth: 1 }}
      >
        {value}
      </Typography>
      {/^http:\/\//i.test(value || "") && (
        <Box
          component="span"
          title={HTTP_BADGE}
          sx={{
            typography: "s3",
            color: "warning.main",
            border: 1,
            borderColor: "warning.main",
            borderRadius: 0.5,
            px: 0.75,
            whiteSpace: "nowrap",
            maxWidth: 1,
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {HTTP_BADGE}
        </Box>
      )}
    </Stack>
  );
}
EndpointCell.propTypes = { value: PropTypes.string };

const EVENTS_MIN_WIDTH = 130;

// How many event chips fit on one line of a column `width` px wide, keeping
// room for the "+N" count when some do not. Widths are estimated, never
// measured, so a cell renders once: 6.5 px a character is wider than Inter
// 11 px (s3) for every event name the gateway knows (the widest,
// budget.exceeded, is 6.1), so a chip counted as fitting is whole. One chip
// always shows, even when none fits: at the column's narrowest it can end in
// an ellipsis, its whole name on hover. Cells pad 16 px a side
// (logs/__tests__/gridFit.js), a chip 6 px and a 1 px border a side.
const CELL_PADDING_PX = 32;
const CHIP_CHAR_PX = 6.5;
const CHIP_CHROME_PX = 14;
const CHIP_GAP_PX = 4;
const MORE_PX = 24;

// Events read by their label everywhere (never the machine slug).
const eventLabel = (name) => webhookEvent(name)?.label || name;

const chipPx = (name) =>
  Math.ceil(eventLabel(name).length * CHIP_CHAR_PX) + CHIP_CHROME_PX;

function eventChipsThatFit(names, width) {
  const room = width - CELL_PADDING_PX;
  let used = 0;
  let shown = 0;
  for (const name of names) {
    const next = used + (shown ? CHIP_GAP_PX : 0) + chipPx(name);
    const rest = names.length - shown - 1;
    if (next + (rest ? CHIP_GAP_PX + MORE_PX : 0) > room) break;
    used = next;
    shown += 1;
  }
  return Math.max(shown, Math.min(names.length, 1));
}

const neverSent = (name) => webhookEvent(name)?.produced === false;
const eventWithNote = (name) =>
  neverSent(name)
    ? `${eventLabel(name)} (never sent by this gateway)`
    : eventLabel(name);

// The width of the cell's column, kept current as the user (or flex)
// resizes it: AG Grid does not re-render a cell for a width change.
function useColumnWidth(column, fallback) {
  const [width, setWidth] = useState(
    () => column?.getActualWidth?.() || fallback,
  );
  useEffect(() => {
    if (!column?.addEventListener) return undefined;
    const update = () => setWidth(column.getActualWidth() || fallback);
    update();
    column.addEventListener("widthChanged", update);
    return () => column.removeEventListener("widthChanged", update);
  }, [column, fallback]);
  return width;
}

// A chip that ends in an ellipsis shows its whole name on hover (title); a
// never-sent one says so in its tooltip instead.
function EventChip({ name, last }) {
  const produced = !neverSent(name);
  const chip = (
    <Box
      component="span"
      data-testid={`webhook-event-${name}`}
      data-produced={String(produced)}
      aria-label={
        produced
          ? eventLabel(name)
          : `${eventLabel(name)}: never sent by this gateway`
      }
      title={produced ? eventLabel(name) : undefined}
      sx={{
        px: 0.75,
        py: 0.125,
        borderRadius: "4px",
        border: 1,
        borderColor: "divider",
        typography: "s3",
        whiteSpace: "nowrap",
        color: produced ? "text.primary" : "text.disabled",
        textDecoration: produced ? "none" : "line-through",
        // Should a font draw wider than estimated, the last chip gives way
        // so the "+N" count stays whole.
        minWidth: 0,
        flexShrink: last ? 100 : 0,
        overflow: "hidden",
        textOverflow: "ellipsis",
      }}
    >
      {eventLabel(name)}
    </Box>
  );
  return produced ? (
    chip
  ) : (
    <Tooltip title="Never sent by this gateway: it does not produce this event.">
      {chip}
    </Tooltip>
  );
}
EventChip.propTypes = {
  name: PropTypes.string.isRequired,
  last: PropTypes.bool,
};

// The subscribed events on one line: the chips that fit the column, then
// "+N" for the rest, whose tooltip and name list them. An event marked as
// never sent (webhookEvents.js; none is) would be muted and say so.
function EventsCell({ value, column }) {
  const names = value || [];
  const width = useColumnWidth(column, EVENTS_MIN_WIDTH);
  const count = eventChipsThatFit(names, width);
  const shown = names.slice(0, count);
  const hidden = names.slice(count);
  return (
    <Stack
      data-testid="webhook-events-cell"
      direction="row"
      flexWrap="nowrap"
      gap={0.5}
      alignItems="center"
      sx={{ height: 1, minWidth: 0, overflow: "hidden", lineHeight: 1.4 }}
    >
      {shown.map((name, index) => (
        <EventChip key={name} name={name} last={index === shown.length - 1} />
      ))}
      {hidden.length > 0 && (
        <Tooltip
          title={
            <Box component="span" sx={{ display: "block" }}>
              {hidden.map((name) => (
                <Box key={name} component="span" sx={{ display: "block" }}>
                  {eventWithNote(name)}
                </Box>
              ))}
            </Box>
          }
        >
          <Box
            component="span"
            tabIndex={0}
            data-testid="webhook-events-more"
            aria-label={`${hidden.length} more ${
              hidden.length === 1 ? "event" : "events"
            }: ${hidden.map(eventWithNote).join(", ")}`}
            sx={{
              flexShrink: 0,
              typography: "s3",
              color: "text.secondary",
              cursor: "default",
            }}
          >
            +{hidden.length}
          </Box>
        </Tooltip>
      )}
    </Stack>
  );
}
EventsCell.propTypes = {
  value: PropTypes.arrayOf(PropTypes.string),
  column: PropTypes.object,
};

function StatusCell({ data }) {
  return (
    <Cell>
      <StatusBadge
        status={data.is_active ? "Active" : "Paused"}
        label={data.is_active ? "Active" : "Paused"}
        role={data.is_active ? "success" : "neutral"}
        size="sm"
      />
    </Cell>
  );
}
StatusCell.propTypes = { data: PropTypes.object };

function LastDeliveryCell({ data, context }) {
  const last = data.lastDelivery;
  if (!last) {
    // The delivery log holds only the newest deliveries: past the cap, a
    // webhook missing from it may still have older ones.
    return (
      <Cell>
        <Typography typography="s2" color="text.disabled">
          {context?.deliveriesCapped
            ? `Not in the newest ${DELIVERY_PAGE_LIMIT}`
            : "None yet"}
        </Typography>
      </Cell>
    );
  }
  const state = deliveryState(last);
  // Why the last delivery failed, in the fixed words its log records (a
  // redirect says to save the final URL); the whole text on hover.
  const reason = last.status !== "delivered" ? last.last_error : "";
  return (
    <Stack
      justifyContent="center"
      alignItems="flex-start"
      gap={0.25}
      sx={{ height: 1, minWidth: 0 }}
    >
      <StatusBadge
        status={state.label}
        label={state.label}
        role={STATUS_ROLE[state.tone] || "neutral"}
        size="sm"
      />
      <Typography typography="s3" color="text.secondary" noWrap>
        <EventTime value={last.last_attempt_at || last.created_at} />
      </Typography>
      {reason && (
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          title={reason}
          sx={{ maxWidth: 1 }}
        >
          {reason}
        </Typography>
      )}
    </Stack>
  );
}
LastDeliveryCell.propTypes = {
  data: PropTypes.object,
  context: PropTypes.object,
};

const Glyph = ({ src }) => (
  <SvgColor src={src} aria-hidden sx={{ width: 14, height: 14 }} />
);
Glyph.propTypes = { src: PropTypes.string.isRequired };

function RowActions({ data, context }) {
  // Send test, Edit and Delete are gateway writes: Owner or Admin only.
  // Deliveries is a read.
  const allowed = Boolean(context.canEdit);
  const write = (label, icon, onClick) => {
    const button = (
      <IconButton
        size="small"
        aria-label={`${label} ${data.name}`}
        onClick={() => onClick(data)}
        disabled={!allowed}
      >
        <Glyph src={icon} />
      </IconButton>
    );
    return allowed ? (
      <Tooltip title={label}>{button}</Tooltip>
    ) : (
      <GatewayAdminOnly allowed={false}>{button}</GatewayAdminOnly>
    );
  };
  return (
    <Stack direction="row" gap={0.5} alignItems="center" sx={{ height: 1 }}>
      <GatewayAdminOnly allowed={allowed}>
        <Button
          size="small"
          variant="outlined"
          onClick={() => context.onTest(data)}
          disabled={!allowed || context.testing}
          aria-label={`Send test to ${data.name}`}
          sx={{ whiteSpace: "nowrap" }}
        >
          Send test
        </Button>
      </GatewayAdminOnly>
      <Tooltip title="Deliveries">
        <IconButton
          size="small"
          aria-label={`Deliveries of ${data.name}`}
          onClick={() => context.onDeliveries(data)}
        >
          <GatewayIcon name="logs" aria-hidden />
        </IconButton>
      </Tooltip>
      {write("Edit", "/assets/icons/ic_edit.svg", context.onEdit)}
      {write("Delete", "/assets/icons/ic_delete.svg", context.onDelete)}
    </Stack>
  );
}
RowActions.propTypes = { data: PropTypes.object, context: PropTypes.object };

// The row actions as one menu, for the stacked card below 640px. The same
// four actions and the same Owner or Admin gate as RowActions.
function CardActions({ data, context }) {
  const [anchor, setAnchor] = useState(null);
  const allowed = Boolean(context.canEdit);
  const pick = (allow, fn) => () => {
    setAnchor(null);
    if (allow) fn(data);
  };
  return (
    <>
      <IconButton
        size="small"
        aria-label={`Actions for ${data.name}`}
        aria-haspopup="menu"
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <FaIcon name="more" />
      </IconButton>
      {/* Anchored to the ... trigger itself, right edges aligned, so the
          menu opens under the button that opened it instead of under the
          whole card, where it read as the next card's menu. */}
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: { sx: { mt: 0.5 } },
        }}
        MenuListProps={{ sx: { "& .MuiMenuItem-root": { minHeight: 32 } } }}
      >
        <MenuItem
          disabled={!allowed || context.testing}
          onClick={pick(allowed, context.onTest)}
        >
          Send test
        </MenuItem>
        <MenuItem onClick={pick(true, context.onDeliveries)}>
          Deliveries
        </MenuItem>
        <MenuItem disabled={!allowed} onClick={pick(allowed, context.onEdit)}>
          Edit
        </MenuItem>
        <MenuItem disabled={!allowed} onClick={pick(allowed, context.onDelete)}>
          Delete
        </MenuItem>
      </Menu>
    </>
  );
}
CardActions.propTypes = { data: PropTypes.object, context: PropTypes.object };

const alwaysRedraw = () => false;

// A fixed width, no flex: a pinned column that flexes takes a share of the
// whole grid and pushes the other columns into a sideways scroll.
const fixed = (width) => ({ width, minWidth: width, flex: 0 });

// The minimum widths add up to 1,026 px: every column is on screen from
// 1280 px (a 1,029 px grid), flex sharing the rest at 1440. At 1024 (773
// px) the row actions stay pinned right and Status stays in view however
// far the middle columns scroll; Last delivery and Created scroll under the
// actions. Names, URLs, the HTTP badge and events end in an ellipsis, whole
// on hover.
const COLUMNS = [
  {
    field: "name",
    headerName: "Webhook",
    minWidth: 122,
    flex: 1.1,
    equals: alwaysRedraw,
    cellRenderer: NameCell,
  },
  {
    field: "url",
    headerName: "Endpoint",
    minWidth: 120,
    flex: 1.1,
    cellRenderer: EndpointCell,
  },
  {
    field: "events",
    headerName: "Events",
    minWidth: EVENTS_MIN_WIDTH,
    flex: 1.5,
    sortable: false,
    cellRenderer: EventsCell,
  },
  {
    field: "is_active",
    headerName: "Status",
    ...fixed(126),
    cellRenderer: StatusCell,
  },
  {
    field: "lastDelivery",
    headerName: "Last delivery",
    // The widest date and time (May 24, 2026, 04:44 AM) whole.
    minWidth: 164,
    flex: 0.9,
    comparator: (a, b) =>
      String(a?.last_attempt_at || a?.created_at || "").localeCompare(
        String(b?.last_attempt_at || b?.created_at || ""),
      ),
    cellRenderer: LastDeliveryCell,
  },
  {
    field: "created_at",
    headerName: "Created",
    minWidth: 136,
    flex: 0.6,
    // "Oct 15, 2025, 03:05 PM" breaks over two lines, never an ellipsis.
    cellStyle: EVENT_TIME_CELL_STYLE,
    cellRenderer: ({ value }) => <EventTime value={value} />,
  },
  {
    // Holds Send test, Deliveries, Edit and Delete whole, so each shows its
    // own tooltip on hover (webhooks/__tests__/ownerOrAdminWrites.test.jsx),
    // and stays in view when the middle columns scroll sideways.
    colId: "actions",
    headerName: "",
    ...fixed(228),
    pinned: "right",
    sortable: false,
    resizable: false,
    cellRenderer: RowActions,
  },
];

// An event matches by the name the page shows ("Guardrail triggered") as
// well as by its slug ("guardrail.triggered").
function matches(webhook, query) {
  if (!query) return true;
  const q = query.toLowerCase();
  return (
    webhook.name?.toLowerCase().includes(q) ||
    webhook.url?.toLowerCase().includes(q) ||
    (webhook.events || []).some(
      (event) =>
        eventLabel(event).toLowerCase().includes(q) ||
        event.toLowerCase().includes(q),
    )
  );
}

// A Create with no reply may still land on the server. The gateway takes no
// idempotency key for it, so the page never sends it again while it may still
// land: it reads the webhook list instead. What the dialog says meanwhile:
const CREATE_CHECK_COPY = {
  checking:
    "The server did not reply. Checking whether the webhook was created…",
  waiting:
    "The server did not reply, and the webhook is not in the list yet. It may still be created, so it is not sent again until the server replies. Your changes are still here.",
  unread:
    "The server did not reply, and the webhook list could not be read. The webhook may still be created. Your changes are still here.",
  failed: "The save did not complete. Your changes are still here. Try again.",
};

// A refusal is the server's answer: nothing was created. A gateway timeout
// or a lost connection says nothing about whether the webhook was stored.
const refusedByServer = (err) => {
  const status = Number(err?.response?.status ?? err?.statusCode);
  return status >= 400 && status < 500 && status !== 408;
};

// The failures the app-wide error handler (src/utils/queryErrorHandler.js)
// has its own words for: a refusal the workspace recovery explains, the
// gateway's sign-in refusal, and the mixed-runs refusal. A failed save of
// one of these is left to it, so it is told once, in those words. Never a
// rate limit: the handler stops before any words of its own for one, so the
// page says it. The status is matched as the handler matches it, so "429"
// counts as well as 429.
const rateLimited = (err) => err?.statusCode == RESPONSE_CODES.LIMIT_REACHED;
const appOwns = (err) =>
  !rateLimited(err) &&
  (isWorkspaceRecoveryHandled(err) ||
    Boolean(getGatewayAuthenticationErrorMessage(err)) ||
    isMixedRunsRefusal(err));

// Webhooks: the organization's endpoints that receive gateway events, and
// every delivery to them, with each failed delivery's retry state.
export default function WebhookManagementSection() {
  // Before the grid reads its saved layout (on grid ready).
  useState(() =>
    migrateColumnState(OLD_LAYOUT_KEY, LAYOUT_KEY, withoutWidthsAndPins),
  );
  const { tab } = useParams();
  const { gatewayId } = useGatewayContext();
  const gatewayConfig = useGatewayConfig(gatewayId);
  // Below 640px the rows are stacked cards (shell contract section 5).
  const theme = useTheme();
  const stacked = useMediaQuery(theme.breakpoints.down(640));
  const navigate = useNavigate();
  const onDeliveries = tab === "delivery";

  const [search, setSearch] = useState("");
  const [dialog, setDialog] = useState(null);
  const [createReadback, setCreateReadback] = useState({
    pending: 0,
    acknowledged: false,
  });
  const [deleteTarget, setDeleteTarget] = useState(null);
  // Keep only the current explicit attempt, in memory rather than a toast or
  // a fabricated delivery row. A fresh send replaces the previous outcome.
  const [testAttempt, setTestAttempt] = useState(null);
  // The test flow the empty Deliveries tile opens.
  const [testPicker, setTestPicker] = useState(false);
  const [searchParams] = useSearchParams();
  const deliveriesOf = searchParams.get("webhook") || null;

  // Creating, editing, deleting and test-sending a webhook are gateway
  // writes: Owner or Admin only, as on Providers, API keys and Budgets.
  const { canEdit } = useGatewayAdmin();
  const {
    data: webhooks,
    isLoading,
    isFetching,
    error,
    refetch,
  } = useWebhooks();
  const { data: events } = useWebhookEvents();
  const noWebhooks = !webhooks?.length;
  const pendingFirstCreate = noWebhooks && createReadback.pending > 0;
  const awaitingFirstReadback = noWebhooks && createReadback.acknowledged;
  useEffect(() => {
    // Cached rows can disappear in a background read. Don't use them as
    // evidence that the list is nonempty until the follow-up read settles.
    if (!noWebhooks && !isFetching && !error && createReadback.acknowledged) {
      setCreateReadback((state) => ({ ...state, acknowledged: false }));
    }
  }, [noWebhooks, isFetching, error, createReadback.acknowledged]);
  // True while the page is on screen. A save that fails once the person has
  // left it is told by the app-wide toast: the page cannot show it.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // Whether the page shows this failed save itself (by its fields or as a
  // snackbar): only while it is on screen, and never a failure the
  // app-wide handler has its own words for. The save hooks ask it about each
  // failure and keep the app-wide toast out of only what the page shows.
  const pageReports = useCallback(
    (err) => mounted.current && !appOwns(err),
    [],
  );
  const createMutation = useCreateWebhook({ pageReports });
  const updateMutation = useUpdateWebhook({ pageReports });
  const deleteMutation = useDeleteWebhook();
  const testMutation = useTestWebhook();

  const latest = useMemo(() => latestDeliveryByWebhook(events), [events]);
  const rows = useMemo(
    () =>
      (webhooks || [])
        .filter((webhook) => matches(webhook, search.trim()))
        .map((webhook) => ({
          ...webhook,
          lastDelivery: latest[webhook.id] || null,
        })),
    [webhooks, search, latest],
  );
  const notes = useMemo(
    () => unproducedNotes((webhooks || []).flatMap((w) => w.events || [])),
    [webhooks],
  );

  // The Deliveries tab keeps its webhook filter in the URL (?webhook=<id>),
  // so a filtered delivery list can be shared and survives a reload.
  const goTo = useCallback(
    (deliveries, webhookId = null) =>
      navigate(
        deliveries
          ? `${DELIVERIES}${webhookId ? `?webhook=${encodeURIComponent(webhookId)}` : ""}`
          : ROOT,
        { replace: true },
      ),
    [navigate],
  );

  const shownDialog = useRef(null);
  const setShownDialog = (next) => {
    shownDialog.current = next;
    setDialog(next);
  };
  const showDialog = (next) =>
    setShownDialog(next ? { ...next, formKey: Symbol() } : null);

  // Keep the same-kind submission lock even if a form is closed: an Edit
  // may proceed during a Create, but another Create waits for the first
  // reply or timeout. The form key limits where either reply may be applied.
  const createSave = usePendingSave();
  const editSave = usePendingSave();
  const activeSave =
    dialog?.webhook || dialog?.createdId != null ? editSave : createSave;
  const timedOut =
    activeSave.timedOut && activeSave.submitted.formKey === dialog?.formKey;
  const currentDraft = useRef(null);
  const rememberDraft = useCallback((draft) => {
    currentDraft.current = draft;
  }, []);
  // Creates whose reply did not arrive in time and whose outcome is not known
  // yet. Each is settled by its own reply or by finding it in the list.
  const createAttempts = useRef([]);
  const listedWebhooks = useRef(webhooks);
  listedWebhooks.current = webhooks;
  const latestSave = useRef(null);

  // Show a check's state on the open form, if it is still the one that asked.
  const markCheck = (formKey, createCheck, attempt) => {
    if (!mounted.current || shownDialog.current?.formKey !== formKey) return;
    setShownDialog({
      ...shownDialog.current,
      createCheck,
      checkFor: createCheck ? attempt : null,
      saveMessage: null,
    });
  };
  const clearCheckFor = (attempt) => {
    if (mounted.current && shownDialog.current?.checkFor === attempt) {
      setShownDialog({
        ...shownDialog.current,
        createCheck: null,
        checkFor: null,
      });
    }
  };

  // A fresh read of the list, or null when it could not be read in time.
  const readList = async () => {
    let timer;
    try {
      const read = await Promise.race([
        Promise.resolve(refetch?.()),
        new Promise((resolve) => {
          timer = setTimeout(() => resolve(null), PENDING_SAVE_TIMEOUT_MS);
        }),
      ]);
      if (!read || read.error || !Array.isArray(read.data)) return null;
      return read.data;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  };

  // Look for an unanswered Create in the list. Found: it was created. Not
  // found while its request is open: it may still land, so wait. Not found
  // after its request failed: it was not created, so it may be sent again.
  const checkCreate = async (attempt, formKey, payload, draft) => {
    if (attempt.checking) return;
    attempt.checking = true;
    // Only a read that began after the first request failed can show it was
    // not created: one begun earlier may predate the row.
    const settledBefore = attempt.settled;
    markCheck(formKey, "checking", attempt);
    const rows = await readList();
    attempt.checking = false;
    if (!mounted.current || attempt.done) return;
    const found = rows?.find(
      (row) =>
        !attempt.knownIds.has(row.id) &&
        row.name === attempt.name &&
        row.url === attempt.url,
    );
    if (found) {
      attempt.finish(found);
      return;
    }
    if (!rows) {
      markCheck(formKey, "unread", attempt);
      return;
    }
    if (!settledBefore) {
      markCheck(formKey, attempt.settled ? "failed" : "waiting", attempt);
      return;
    }
    attempt.done = true;
    markCheck(formKey, payload ? null : "failed", attempt);
    if (payload && shownDialog.current?.formKey === formKey) {
      latestSave.current(payload, { checked: true, draft });
    }
  };

  // Track every POST: a nonempty cached list can become empty before the
  // reply or readback arrives. The dialog can time out or close on its own.
  const trackCreateReadback = async (request) => {
    setCreateReadback((state) => ({
      ...state,
      pending: state.pending + 1,
    }));
    let acknowledged = false;
    try {
      const result = await request();
      acknowledged = true;
      return result;
    } finally {
      if (mounted.current) {
        setCreateReadback((state) => ({
          pending: state.pending - 1,
          acknowledged: state.acknowledged || acknowledged,
        }));
      }
    }
  };

  const save = (payload, { checked = false, draft } = {}) => {
    const asked = shownDialog.current;
    if (!asked) return;
    const editing = payload.id != null;
    const sentDraft = draft ?? JSON.stringify(currentDraft.current);
    if (!editing && !checked) {
      // While an earlier Create of this form or this name has no known
      // outcome, the button checks the list rather than sending it again.
      const earlier = createAttempts.current.find(
        (attempt) =>
          attempt.timedOut &&
          !attempt.done &&
          (attempt.formKey === asked.formKey || attempt.name === payload.name),
      );
      if (earlier) {
        checkCreate(earlier, asked.formKey, payload, sentDraft);
        return;
      }
    }
    const flow = editing ? editSave : createSave;
    const mutation = editing ? updateMutation : createMutation;
    const action = editing ? "saved" : "created";
    const ownsForm = (token) =>
      shownDialog.current?.formKey === token.snapshot.formKey;
    const reportSuccess = (stillOpen) =>
      enqueueSnackbar(
        stillOpen ? `Webhook ${action}` : `Webhook ${payload.name} ${action}`,
        { variant: "success" },
      );
    const reportFailure = (err, token) => {
      // A timeout belongs in the form. The app-wide handler reports gateway
      // sign-in and workspace errors in its own words.
      if (!mounted.current || isPendingSaveTimeout(err) || appOwns(err)) return;
      if (ownsForm(token)) {
        const refused = webhookFieldRefusals(
          err,
          payload,
          currentDraft.current?.form,
        );
        if (refused) {
          setShownDialog({
            ...shownDialog.current,
            fieldRefusals: refused.fields,
          });
          if (refused.otherMessages.length) {
            enqueueSnackbar(refused.otherMessages.join(" "), {
              variant: "error",
            });
          }
          return;
        }
      }
      enqueueSnackbar(
        getErrorMessage(
          err,
          editing ? "Failed to save the webhook" : "Failed to create webhook",
        ),
        { variant: "error" },
      );
    };

    const succeeded = (result, completed) => {
      if (!ownsForm(completed)) {
        reportSuccess(false);
        return;
      }
      if (completed.snapshot.draft === JSON.stringify(currentDraft.current)) {
        reportSuccess(true);
        showDialog(null);
        return;
      }
      // A successful Create makes this same draft an Edit. A second save
      // updates the webhook just created rather than posting another one.
      const createdId = editing ? asked.createdId : result?.id;
      const saveUnavailable = !editing && createdId == null;
      let saveMessage = editing
        ? "Saved. Your newer changes are not saved yet."
        : "Webhook created. Your newer changes are not saved yet.";
      if (saveUnavailable) {
        saveMessage =
          "Webhook created. Open it from the list to save more changes.";
      }
      setShownDialog({
        ...shownDialog.current,
        createdId,
        saveMessage,
        saveUnavailable,
        createCheck: null,
        checkFor: null,
      });
    };

    // A Create keeps what is needed to find it in the list if no reply
    // comes: its name and URL, and the webhooks already listed when it was
    // sent, so an older webhook is never taken for it.
    const attempt = editing
      ? null
      : {
          formKey: asked.formKey,
          name: payload.name,
          url: payload.url,
          knownIds: new Set((listedWebhooks.current || []).map(({ id }) => id)),
          timedOut: false,
          settled: false,
          checking: false,
          done: false,
          token: null,
        };
    if (attempt) {
      // Found in the list: finish as if the reply had come. Its reply, if it
      // still comes, is then left unsaid.
      attempt.finish = (row) => {
        if (attempt.done) return;
        attempt.done = true;
        clearCheckFor(attempt);
        succeeded(row, attempt.token);
      };
    }

    const request = () => mutation.mutateAsync(payload);
    const sendCreate = async () => {
      try {
        return await trackCreateReadback(request);
      } finally {
        attempt.settled = true;
      }
    };
    const token = flow.run(
      { formKey: asked.formKey, draft: sentDraft },
      editing ? request : sendCreate,
      {
        onSuccess: (result, completed) => {
          if (attempt) {
            if (attempt.done) return;
            attempt.done = true;
            clearCheckFor(attempt);
          }
          succeeded(result, completed);
        },
        onError: (err, completed) => {
          if (attempt) {
            if (isPendingSaveTimeout(err)) {
              // No reply yet: it may still land. Look in the list rather
              // than offering to send it again.
              attempt.timedOut = true;
              if (ownsForm(completed))
                checkCreate(attempt, completed.snapshot.formKey, null);
              return;
            }
            if (attempt.done) return;
            if (attempt.timedOut) {
              if (refusedByServer(err)) {
                attempt.done = true;
                clearCheckFor(attempt);
              } else if (
                !attempt.checking &&
                shownDialog.current?.checkFor === attempt
              ) {
                markCheck(shownDialog.current.formKey, "failed", attempt);
              }
            }
          }
          reportFailure(err, completed);
        },
        onStale: (outcome, completed) => {
          if (attempt) {
            if (attempt.done) return;
            if (outcome.ok || refusedByServer(outcome.error)) {
              attempt.done = true;
              clearCheckFor(attempt);
            }
          }
          // A newer request in the same form owns all its feedback. A reply
          // to a closed form may still get a receipt, but never change the UI
          // of the form now on screen.
          if (!mounted.current || ownsForm(completed)) return;
          if (outcome.ok) reportSuccess(false);
          else reportFailure(outcome.error, completed);
        },
      },
    );
    if (token) {
      if (attempt) {
        attempt.token = token;
        createAttempts.current = [
          ...createAttempts.current.filter(({ done }) => !done),
          attempt,
        ];
      }
      setShownDialog({
        ...asked,
        saveMessage: null,
        fieldRefusals: null,
        createCheck: null,
        checkFor: null,
      });
    }
  };
  latestSave.current = save;

  const remove = () => {
    if (!deleteTarget) return;
    deleteMutation.mutate(deleteTarget.id, {
      onSuccess: () => {
        enqueueSnackbar("Webhook deleted", { variant: "success" });
        setDeleteTarget(null);
      },
      onError: () =>
        enqueueSnackbar("Failed to delete webhook", { variant: "error" }),
    });
  };

  // Guard the interval before React Query's pending state reaches the controls,
  // and let only the active send settle its result.
  const testInFlight = useRef(null);
  const dismissTestAttempt = useCallback(() => {
    // Switching tabs hides the card but does not dismiss a pending result.
    if (testInFlight.current) testInFlight.current.dismissed = true;
    setTestAttempt(null);
  }, []);

  // Esc closes the test result card, unless a dialog or menu above it has
  // already taken the key.
  const hasTestAttempt = testAttempt !== null;
  const overlayOpen = dialog !== null || Boolean(deleteTarget) || testPicker;
  useEffect(() => {
    if (!hasTestAttempt || overlayOpen) return undefined;
    const onKey = (event) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        dismissTestAttempt();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [dismissTestAttempt, hasTestAttempt, overlayOpen]);

  const sendTest = (webhook) => {
    if (!canEdit || testInFlight.current || testMutation.isPending)
      return false;
    const target = { id: webhook.id, name: webhook.name, url: webhook.url };
    const pending = { dismissed: false };
    testInFlight.current = pending;
    setTestAttempt({ ...target, label: "Sending test…", tone: "info" });
    const finish = () => {
      if (testInFlight.current !== pending) return false;
      testInFlight.current = null;
      return mounted.current;
    };
    testMutation.mutate(webhook.id, {
      onSuccess: (result) => {
        if (!finish()) return;
        const code = result?.status_code;
        const delivered =
          result?.success !== false && code >= 200 && code < 300;
        const error = typeof result?.error === "string" ? result.error : "";
        const outcome = {
          ...target,
          label: delivered ? "Delivered" : "Not delivered",
          tone: delivered ? "success" : "danger",
          response: code == null ? "No receiver response" : `HTTP ${code}`,
          error,
        };
        if (!delivered && isPhoneToastWidth(window.innerWidth)) {
          // The result card already reports the receiver's answer. A second,
          // expandable warning can cover View deliveries on a phone.
          if (!pending.dismissed) setTestAttempt(outcome);
          return;
        }
        setTestAttempt(outcome);
        if (delivered) {
          enqueueSnackbar(`Test delivered: ${webhook.name} answered ${code}`, {
            variant: "success",
          });
        } else {
          const answer = code == null ? "nothing" : `HTTP ${code}`;
          enqueueSnackbar(
            `Test not delivered: ${webhook.name} answered ${answer}${error ? `: ${error}` : ""}`,
            { variant: "warning" },
          );
        }
      },
      onError: (err) => {
        if (!finish()) return;
        const error = getErrorMessage(err, "The test could not be confirmed");
        // A request error may precede dispatch, or leave its outcome unknown.
        // It is not evidence of a receiver response or a completed delivery.
        setTestAttempt({
          ...target,
          label: "Test result unavailable",
          tone: "warning",
          error,
          uncertain: true,
        });
        enqueueSnackbar(error, { variant: "error" });
      },
    });
    return true;
  };

  const createButton = (
    <GatewayAdminOnly allowed={canEdit}>
      <Button
        variant="contained"
        color="primary"
        onClick={() => showDialog({ webhook: null })}
        disabled={!canEdit}
      >
        Create webhook
      </Button>
    </GatewayAdminOnly>
  );

  const rowContext = {
    canEdit,
    deliveriesCapped: (events || []).length >= DELIVERY_PAGE_LIMIT,
    testing: testMutation.isPending,
    onTest: sendTest,
    onEdit: (row) =>
      showDialog({ webhook: webhooks?.find(({ id }) => id === row.id) || row }),
    onDelete: setDeleteTarget,
    onDeliveries: (webhook) => goTo(true, webhook.id),
  };

  let createReadbackStatus;
  if (awaitingFirstReadback) {
    createReadbackStatus = {
      icon: "webhooks",
      title: isFetching
        ? "Refreshing webhooks…"
        : "Waiting for the new webhook",
      description:
        "The webhook was created and will appear when the list is up to date.",
      ...(!isFetching && {
        actionLabel: "Refresh list",
        onAction: () => refetch?.(),
      }),
    };
  } else if (pendingFirstCreate) {
    createReadbackStatus = {
      icon: "webhooks",
      title: createSave.pending
        ? "Creating webhook…"
        : "Creation not confirmed yet",
      description: "The list will update when the gateway replies.",
      ...(canEdit && {
        actionLabel: "Create webhook",
        onAction: () => showDialog({ webhook: null }),
      }),
    };
  }

  let endpoints;
  if (isLoading) {
    endpoints = (
      <Stack spacing={1} data-testid="webhooks-loading">
        <Skeleton variant="rounded" height={32} width={320} />
        {stacked ? (
          <StackedCardsSkeleton />
        ) : (
          <Skeleton variant="rounded" height={160} />
        )}
      </Stack>
    );
  } else if (error) {
    endpoints = (
      <GatewayEmptyState
        icon="webhooks"
        title="Couldn't load your webhooks"
        description={error.message || "The webhooks request failed."}
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  } else if (createReadbackStatus) {
    endpoints = (
      <Box role="status">
        <GatewayEmptyState {...createReadbackStatus} />
      </Box>
    );
  } else {
    endpoints = (
      <>
        {!noWebhooks && (
          <GatewayFilterBar
            search={search}
            onSearchChange={setSearch}
            searchPlaceholder="Search name, URL or event"
          />
        )}
        <EnforcementNote ids={notes} />
        {stacked && rows.length > 0 ? (
          <StackedRowCards
            aria-label="Webhooks"
            rows={rows}
            getId={(webhook) => webhook.id}
            onOpen={(webhook) => rowContext.onDeliveries(webhook)}
            renderTitle={(webhook) => webhook.name}
            renderMeta={(webhook) => [
              webhook.url,
              `Events: ${(webhook.events || []).map(eventLabel).join(", ") || "None"}`,
              webhook.lastDelivery ? (
                <>
                  Last delivery: {deliveryState(webhook.lastDelivery).label},{" "}
                  <EventTime
                    value={
                      webhook.lastDelivery.last_attempt_at ||
                      webhook.lastDelivery.created_at
                    }
                  />
                </>
              ) : (
                "Last delivery: none yet"
              ),
            ]}
            renderStatus={(webhook) => <StatusCell data={webhook} />}
            renderAction={(webhook) => (
              <CardActions data={webhook} context={rowContext} />
            )}
          />
        ) : (
          <GatewayGrid
            rowData={rows}
            columnDefs={COLUMNS}
            stateKey={LAYOUT_KEY}
            getRowId={(params) => params.data.id}
            rowHeight={ROW_HEIGHT}
            // Grows to its rows and, at 1024, the sideways scrollbar under them.
            height="auto"
            domLayout="autoHeight"
            // At 1024 Last delivery and Created sit past the right edge until
            // the grid scrolls: the shade sits beside the pinned row actions,
            // where they are, and the cells take focus, so the arrow keys
            // reach them (AG Grid scrolls the focused cell into view).
            scrollCue
            scrollCueAtPinned
            suppressCellFocus={false}
            context={rowContext}
            emptyState={
              noWebhooks
                ? {
                    icon: "webhooks",
                    title: "No webhooks yet",
                    description:
                      "Get a signed POST on your endpoint when a request errors, a guardrail fires, or any request completes.",
                    actionLabel: canEdit ? "Create webhook" : undefined,
                    onAction: canEdit
                      ? () => showDialog({ webhook: null })
                      : undefined,
                  }
                : { variant: "no-results", onAction: () => setSearch("") }
            }
          />
        )}
      </>
    );
  }

  return (
    <GatewayPageFrame
      adminNotice
      title="Webhooks"
      description="Send gateway events to your own endpoints, signed with your secret, and see their deliveries."
      actions={
        // D2: while there are no webhooks the tile (on either tab) holds the
        // one Create webhook, so the header holds back its duplicate. With
        // webhooks it stays, beside a Deliveries tile's Send a test or Try
        // again.
        isLoading || error || (webhooks || []).length === 0
          ? undefined
          : createButton
      }
    >
      <CustomTabs
        value={onDeliveries ? 1 : 0}
        onChange={(_, next) => {
          // The latest test belongs to the Endpoints tab.
          if (next === 1) setTestAttempt(null);
          goTo(next === 1);
        }}
        variant="scrollable"
        scrollButtons={false}
        sx={{
          boxShadow: "none",
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Tab
          label={
            webhooks?.length ? `Webhooks (${webhooks.length})` : "Webhooks"
          }
        />
        <Tab label="Deliveries" />
      </CustomTabs>

      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        message={LOGGING_OFF_MESSAGE}
      />

      {testAttempt && (
        <Box
          role="status"
          aria-label="Latest webhook test"
          aria-live="polite"
          sx={{
            p: 2,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.neutral",
          }}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            gap={1.5}
            alignItems={{ xs: "flex-start", sm: "center" }}
          >
            <Stack
              gap={0.5}
              sx={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}
            >
              <Typography typography="s1" fontWeight={500}>
                Test to {testAttempt.name}
              </Typography>
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ fontFamily: GATEWAY_MONO }}
              >
                {testAttempt.url}
              </Typography>
              <Stack
                direction="row"
                gap={1}
                alignItems="center"
                flexWrap="wrap"
              >
                <StatusBadge
                  status={testAttempt.label}
                  label={testAttempt.label}
                  role={testAttempt.tone}
                  size="sm"
                />
                {testAttempt.response && (
                  <Typography typography="s2">
                    {testAttempt.response}
                  </Typography>
                )}
              </Stack>
              {testAttempt.error && (
                <Typography typography="s2" color="error.main">
                  {testAttempt.error}
                </Typography>
              )}
              {testAttempt.uncertain && (
                <Typography typography="s2" color="text.secondary">
                  Check deliveries before sending another test.
                </Typography>
              )}
            </Stack>
            <Button
              variant="outlined"
              onClick={() => goTo(true, testAttempt.id)}
              sx={{ flexShrink: 0 }}
            >
              View deliveries
            </Button>
            <Button
              variant="outlined"
              onClick={dismissTestAttempt}
              sx={{ flexShrink: 0 }}
            >
              Dismiss
            </Button>
          </Stack>
        </Box>
      )}

      {onDeliveries ? (
        <WebhookEventLog
          webhooks={webhooks || []}
          webhookId={deliveriesOf}
          onWebhookChange={(id) => goTo(true, id)}
          // An Owner or Admin gets the test flow itself, focus inside it, on
          // this tab where the test's delivery lands. Anyone else is taken to
          // the webhooks, where the test stays an Owner or Admin action.
          onOpenEndpoints={
            canEdit ? () => setTestPicker(true) : () => goTo(false)
          }
          noWebhooks={!isLoading && !error && noWebhooks}
          createReadbackStatus={createReadbackStatus}
          onCreateWebhook={
            canEdit ? () => showDialog({ webhook: null }) : undefined
          }
        />
      ) : (
        endpoints
      )}

      <CreateEditWebhookDialog
        open={dialog !== null}
        onClose={() => showDialog(null)}
        onSubmit={save}
        onDraftChange={rememberDraft}
        webhook={dialog?.webhook || null}
        currentName={
          webhooks?.find(
            ({ id }) => id === (dialog?.webhook?.id ?? dialog?.createdId),
          )?.name
        }
        createdId={dialog?.createdId}
        isPending={activeSave.pending}
        timedOut={timedOut}
        createCheck={dialog?.createCheck || null}
        saveMessage={
          dialog?.createCheck
            ? CREATE_CHECK_COPY[dialog.createCheck]
            : timedOut
              ? activeSave.error.message
              : dialog?.saveMessage
        }
        saveUnavailable={dialog?.saveUnavailable}
        fieldRefusals={dialog?.fieldRefusals}
      />

      <SendTestDialog
        open={testPicker}
        webhooks={webhooks || []}
        isPending={testMutation.isPending}
        onClose={() => setTestPicker(false)}
        onSend={(webhook) => {
          if (sendTest(webhook)) setTestPicker(false);
        }}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        title="Delete webhook?"
        message={`${deleteTarget?.name || "This webhook"} stops receiving events, and this cannot be undone.`}
        confirmLabel="Delete webhook"
        confirmColor="error"
        isLoading={deleteMutation.isPending}
        onConfirm={remove}
        showClose
      />
    </GatewayPageFrame>
  );
}
