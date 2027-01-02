import StatusBadge from "src/components/status-badge/StatusBadge";
import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import {
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
} from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { isPendingSaveTimeout, usePendingSave } from "../hooks/usePendingSave";
import { CopyButton, KeyValueList } from "../settings/ui";
import { copyText } from "../models/copyText";
import EventTime from "../components/EventTime";
import { formatEventTime } from "../utils/eventTime";
import { useRetryWebhookEvent, useWebhookEvents } from "./hooks/useWebhooks";
import { isAlreadyDeliveredRefusal } from "./webhookErrors";
import {
  DELIVERY_PAGE_LIMIT,
  LIST_NOT_RETRIED_NOTE,
  RETRY_NOTE,
  WEBHOOK_EVENTS,
  canMarkForRetry,
  deliveryNote,
  deliveryState,
  needsNotRetriedNote,
  needsRetryNote,
  webhookEvent,
} from "./webhookEvents";
import { GATEWAY_MONO } from "../utils/fonts";
import DeliveryCards from "./DeliveryCards";
import { STATUS_ROLE } from "./deliveryStatusRole";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";

// Beside the deliveries it is about: how a delivery will be retried ("retry"),
// or that a Failed or Gave up one will not be ("not-retried").
function DeliveryNote({ kind, text }) {
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      data-testid={`webhook-${kind}-note`}
    >
      {text}
    </Typography>
  );
}
DeliveryNote.propTypes = {
  kind: PropTypes.oneOf(["retry", "not-retried"]).isRequired,
  text: PropTypes.string.isRequired,
};

const PAGE_LIMIT = DELIVERY_PAGE_LIMIT;
const ROW_HEIGHT = 44;

const STATUS_FILTERS = [
  { value: "all", label: "Any status" },
  { value: "delivered", label: "Delivered" },
  { value: "pending", label: "Queued or failed, will try again" },
  { value: "failed", label: "Failed" },
  { value: "dead_letter", label: "Gave up" },
];

const eventLabel = (type) =>
  type === "test" ? "Test" : webhookEvent(type)?.label || type;

const Cell = ({ children }) => (
  <Box sx={{ display: "flex", alignItems: "center", height: 1, minWidth: 0 }}>
    {children}
  </Box>
);
Cell.propTypes = { children: PropTypes.node };

function StatusCell({ data }) {
  const state = deliveryState(data);
  return (
    <Cell>
      <StatusBadge
        status={state.label}
        label={state.label}
        role={STATUS_ROLE[state.tone] || "neutral"}
        size="sm"
      />
    </Cell>
  );
}
StatusCell.propTypes = { data: PropTypes.object };

function deliveryError(delivery) {
  return (
    delivery.last_error ||
    (delivery.last_response_code >= 300
      ? `HTTP ${delivery.last_response_code}`
      : "")
  );
}

function ErrorCell({ value }) {
  return (
    <Cell>
      <Typography
        typography="s2"
        color={value ? "error.main" : "text.disabled"}
        noWrap
        title={value || undefined}
      >
        {value || "—"}
      </Typography>
    </Cell>
  );
}
ErrorCell.propTypes = { value: PropTypes.string };

const COLUMNS = [
  {
    field: "created_at",
    headerName: "Time",
    minWidth: 170,
    flex: 0.9,
    sort: "desc",
    valueFormatter: ({ value }) => formatEventTime(value),
    cellRenderer: ({ value }) => <EventTime value={value} />,
  },
  {
    field: "event_type",
    headerName: "Event",
    minWidth: 170,
    flex: 0.9,
    valueFormatter: ({ value }) => eventLabel(value),
  },
  {
    field: "webhook_name",
    headerName: "Webhook",
    minWidth: 150,
    flex: 0.8,
  },
  {
    field: "status",
    headerName: "Status",
    minWidth: 150,
    flex: 1.1,
    valueGetter: ({ data }) => deliveryState(data).label,
    cellRenderer: StatusCell,
  },
  {
    field: "attempts",
    headerName: "Attempts",
    cellStyle: { fontVariantNumeric: "tabular-nums" },
    minWidth: 110,
    flex: 0.5,
  },
  {
    field: "last_response_code",
    headerName: "Response",
    cellStyle: { fontVariantNumeric: "tabular-nums" },
    minWidth: 110,
    flex: 0.5,
    valueFormatter: ({ value }) => (value == null ? "—" : String(value)),
  },
  {
    field: "last_error",
    headerName: "Error",
    minWidth: 200,
    flex: 1.3,
    valueGetter: ({ data }) => deliveryError(data),
    cellRenderer: ErrorCell,
  },
];

const ALREADY_DELIVERED = "This delivery has already been delivered.";
const PAYLOAD_REFERENCE_TYPES = new Map([
  ["request_id", "Request"],
  ["webhook_id", "Webhook"],
  ["batch_id", "Batch"],
  ["org_id", "Organization"],
  ["organization_id", "Organization"],
]);

function payloadPreview(payload) {
  const references = [];
  const text = JSON.stringify(
    payload,
    (key, value) => {
      const type = PAYLOAD_REFERENCE_TYPES.get(key);
      if (!type) return value;
      // The toolbar already has the top-level request reference.
      if (key !== "request_id" || value !== payload.request_id) {
        const usable =
          (typeof value === "string" && value !== "") ||
          typeof value === "number";
        const sameType = references.filter(
          (reference) => reference.type === type,
        );
        if (
          usable &&
          !sameType.some((reference) => reference.value === String(value))
        ) {
          const count = sameType.length + 1;
          const suffix = count > 1 ? ` ${count}` : "";
          references.push({
            type,
            label: `${type} reference${suffix}`,
            copyName: `Copy reference for ${type.toLowerCase()}${suffix}`,
            value: String(value),
          });
        }
      }
      return undefined;
    },
    2,
  );
  return { references, text };
}

function DeliveryDrawer({
  delivery,
  onClose,
  onRetry,
  retrying,
  retryTimedOut,
  alreadyDelivered,
  canEdit,
}) {
  const [showPayload, setShowPayload] = useState(false);
  const checkingDetails = alreadyDelivered && delivery.status !== "delivered";
  const state = deliveryState(
    checkingDetails ? { status: "delivered" } : delivery,
  );
  const payload = delivery.payload ?? {};
  const requestId = payload.request_id;
  const preview = showPayload ? payloadPreview(payload) : null;
  const error = deliveryError(delivery);
  const note = alreadyDelivered ? null : deliveryNote(delivery);
  return (
    <GatewayDetailDrawer
      open
      onClose={onClose}
      title={eventLabel(delivery.event_type)}
      subtitle={
        <>
          {delivery.webhook_name || "Webhook"} ·{" "}
          <EventTime value={delivery.created_at} />
        </>
      }
      actions={
        !alreadyDelivered && canMarkForRetry(delivery) ? (
          <GatewayAdminOnly allowed={canEdit}>
            <Button
              variant="outlined"
              onClick={() => onRetry(delivery)}
              disabled={!canEdit || retrying}
            >
              {retrying ? "Trying again…" : "Try again"}
            </Button>
          </GatewayAdminOnly>
        ) : null
      }
    >
      <Stack spacing={2.5}>
        {note && <DeliveryNote kind={note.kind} text={note.text} />}
        {alreadyDelivered && (
          <Typography typography="s2" role="status">
            {ALREADY_DELIVERED}
          </Typography>
        )}
        {retryTimedOut && (
          <Typography typography="s2" role="status" color="error.main">
            The server did not reply. Check this delivery before trying again.
          </Typography>
        )}
        <KeyValueList
          rows={[
            {
              label: "Status",
              value: (
                <StatusBadge
                  status={state.label}
                  label={state.label}
                  role={STATUS_ROLE[state.tone] || "neutral"}
                  size="sm"
                />
              ),
            },
            {
              label: "Attempts",
              value: String(delivery.attempts ?? 0),
              hidden: checkingDetails,
            },
            {
              label: "Response",
              hidden: checkingDetails,
              value:
                delivery.last_response_code == null
                  ? "No response"
                  : String(delivery.last_response_code),
            },
            {
              label: "Last attempt",
              hidden: checkingDetails,
              value: (
                <EventTime
                  value={delivery.last_attempt_at}
                  fallback="Not attempted"
                />
              ),
            },
            {
              label: "Error",
              value: error,
              hidden: checkingDetails || !error,
            },
          ]}
        />
        <Box>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            gap={1}
            sx={(theme) => ({
              mb: 1,
              [theme.breakpoints.down("sm")]: {
                "& .MuiButtonBase-root": { minHeight: 44, minWidth: 44 },
              },
            })}
          >
            <Button
              variant="outlined"
              aria-expanded={showPayload}
              onClick={() => setShowPayload((open) => !open)}
            >
              {showPayload ? "Hide payload" : "Show payload"}
            </Button>
            <Stack direction="row" alignItems="center" gap={1}>
              {requestId && (
                <Button
                  variant="outlined"
                  onClick={() =>
                    copyText(String(requestId), "Reference copied")
                  }
                >
                  Copy reference
                </Button>
              )}
              <CopyButton
                text={JSON.stringify(payload, null, 2)}
                label="Copy payload"
              />
            </Stack>
          </Stack>
          {preview && (
            <>
              {requestId && (
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ mb: 1 }}
                >
                  Request ID is hidden from this preview.
                </Typography>
              )}
              {preview.references.length > 0 && (
                <Stack sx={{ mb: 1 }}>
                  {preview.references.map(({ label, copyName, value }) => (
                    <Stack
                      key={label}
                      direction="row"
                      alignItems="center"
                      justifyContent="space-between"
                      gap={1}
                    >
                      <Typography typography="s2" color="text.secondary">
                        {label}
                      </Typography>
                      <Button
                        variant="outlined"
                        aria-label={copyName}
                        onClick={() => copyText(value, "Reference copied")}
                      >
                        Copy reference
                      </Button>
                    </Stack>
                  ))}
                </Stack>
              )}
              <Box
                component="pre"
                sx={{
                  m: 0,
                  p: 1.5,
                  borderRadius: 1,
                  border: 1,
                  borderColor: "divider",
                  bgcolor: "background.neutral",
                  typography: "s2",
                  fontFamily: GATEWAY_MONO,
                  overflowWrap: "anywhere",
                  whiteSpace: "pre-wrap",
                }}
              >
                {preview.text}
              </Box>
            </>
          )}
        </Box>
      </Stack>
    </GatewayDetailDrawer>
  );
}

DeliveryDrawer.propTypes = {
  delivery: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onRetry: PropTypes.func.isRequired,
  retrying: PropTypes.bool,
  retryTimedOut: PropTypes.bool,
  alreadyDelivered: PropTypes.bool,
  canEdit: PropTypes.bool,
};

// Filter at the source before the API's newest-100 cap. Pending includes
// queued deliveries and failed attempts awaiting their scheduled retry.
const WebhookEventLog = ({
  webhooks = [],
  webhookId,
  onWebhookChange,
  onOpenEndpoints,
  onTileChange,
  noWebhooks = false,
  createReadbackStatus,
  onCreateWebhook,
}) => {
  const [status, setStatus] = useState("all");
  const [eventType, setEventType] = useState("all");
  const params = {
    ...(webhookId ? { webhook_id: webhookId } : {}),
    ...(status !== "all" ? { status } : {}),
    ...(eventType !== "all" ? { event_type: eventType } : {}),
  };
  const {
    data: events,
    isLoading,
    error,
    refetch,
  } = useWebhookEvents(Object.keys(params).length ? params : undefined);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const retryMutation = useRetryWebhookEvent({
    pageReports: (error) => mounted.current && isAlreadyDeliveredRefusal(error),
  });
  const retrySave = usePendingSave();
  // Retrying a delivery sends it again: Owner or Admin only.
  const { canEdit } = useGatewayAdmin();
  const [selection, setSelection] = useState(null);
  const selected = useRef(null);
  const selectDelivery = (id) => {
    const next = id == null ? null : { id };
    selected.current = next;
    setSelection(next);
  };
  const closeDelivery = () => selectDelivery(null);
  const selectedId = selection?.id;
  const stacked = useCardLayout();
  const selectedDelivery = events?.find((event) => event.id === selectedId);
  const retryError = retrySave.submitted === selection ? retrySave.error : null;
  const alreadyDelivered = isAlreadyDeliveredRefusal(retryError);
  const retryTimedOut = isPendingSaveTimeout(retryError);
  const rows = events || [];

  const retry = (delivery) => {
    const owner = selected.current;
    if (!canEdit || owner?.id !== delivery.id) return;
    retrySave.run(owner, () => retryMutation.mutateAsync(delivery.id), {
      onSuccess: () => {
        if (
          !mounted.current ||
          (selected.current && selected.current !== owner)
        )
          return;
        enqueueSnackbar(
          "Trying again: the delivery goes out within 30 seconds",
          { variant: "success" },
        );
        if (selected.current === owner) closeDelivery();
      },
      onError: (error) => {
        if (!mounted.current || isPendingSaveTimeout(error)) return;
        if (isAlreadyDeliveredRefusal(error)) {
          if (!selected.current)
            enqueueSnackbar(ALREADY_DELIVERED, { variant: "info" });
          return;
        }
        enqueueSnackbar("The delivery could not be sent again", {
          variant: "error",
        });
      },
    });
  };

  const filtered =
    Boolean(webhookId) || status !== "all" || eventType !== "all";
  // Nothing sent yet and nothing filtered: the tab is the empty tile alone,
  // with no filters or hints over nothing.
  const emptyTile = !isLoading && !filtered && rows.length === 0;
  // Told to the page while the tab shows its error or empty tile, and undone
  // on leaving.
  const failedToLoad = Boolean(error) && !events;
  const tile = failedToLoad || emptyTile;
  useEffect(() => {
    onTileChange?.(tile);
  }, [tile, onTileChange]);
  useEffect(() => () => onTileChange?.(false), [onTileChange]);

  if (failedToLoad) {
    return (
      <GatewayEmptyState
        icon="webhooks"
        title="Couldn't load deliveries"
        description={error.message || "The deliveries request failed."}
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  }

  const fieldSx = {
    minWidth: 180,
    "& .MuiOutlinedInput-root": { height: 32, typography: "s2" },
  };

  return (
    <>
      {!emptyTile && (
        <>
          <GatewayFilterBar
            actions={
              events?.length >= PAGE_LIMIT ? (
                <Typography typography="s2" color="text.secondary">
                  Newest {PAGE_LIMIT} matching deliveries
                </Typography>
              ) : null
            }
          >
            <TextField
              select
              size="small"
              value={webhookId || "all"}
              onChange={(event) =>
                onWebhookChange?.(
                  event.target.value === "all" ? null : event.target.value,
                )
              }
              inputProps={{ "aria-label": "Webhook" }}
              sx={fieldSx}
            >
              <MenuItem value="all">All webhooks</MenuItem>
              {webhooks.map((webhook) => (
                <MenuItem key={webhook.id} value={webhook.id}>
                  {webhook.name}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              select
              size="small"
              value={status}
              onChange={(event) => setStatus(event.target.value)}
              inputProps={{ "aria-label": "Status" }}
              sx={fieldSx}
            >
              {STATUS_FILTERS.map((option) => (
                <MenuItem key={option.value} value={option.value}>
                  {option.label}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              select
              size="small"
              value={eventType}
              onChange={(event) => setEventType(event.target.value)}
              inputProps={{ "aria-label": "Event type" }}
              sx={fieldSx}
            >
              <MenuItem value="all">Any event type</MenuItem>
              {[...WEBHOOK_EVENTS, { value: "test", label: "Test" }].map(
                (option) => (
                  <MenuItem key={option.value} value={option.value}>
                    {option.label}
                  </MenuItem>
                ),
              )}
            </TextField>
          </GatewayFilterBar>
          <Typography typography="s2" color="text.secondary">
            Filters apply before the newest-{PAGE_LIMIT} limit.
          </Typography>

          {needsRetryNote(rows) && (
            <DeliveryNote kind="retry" text={RETRY_NOTE} />
          )}
          {needsNotRetriedNote(rows) && (
            <DeliveryNote kind="not-retried" text={LIST_NOT_RETRIED_NOTE} />
          )}
        </>
      )}

      {emptyTile && createReadbackStatus ? (
        <Box role="status">
          <GatewayEmptyState {...createReadbackStatus} />
        </Box>
      ) : stacked && isLoading ? (
        <StackedCardsSkeleton />
      ) : stacked && !isLoading && rows.length > 0 ? (
        <DeliveryCards
          rows={rows}
          onOpen={(delivery) => selectDelivery(delivery.id)}
          eventLabel={eventLabel}
          errorOf={deliveryError}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : rows}
          loading={isLoading}
          columnDefs={COLUMNS}
          scrollCue
          stateKey="gateway-webhook-deliveries"
          getRowId={(p) => p.data.id}
          rowHeight={ROW_HEIGHT}
          onRowClicked={(event) => selectDelivery(event.data.id)}
          emptyState={
            filtered
              ? {
                  variant: "no-results",
                  onAction: () => {
                    setStatus("all");
                    setEventType("all");
                    onWebhookChange?.(null);
                  },
                }
              : noWebhooks
                ? // With no webhook there is nothing to test: lead with
                  // creating one (D2, the one create action is this one).
                  {
                    icon: "webhooks",
                    title: "No deliveries yet",
                    description: onCreateWebhook
                      ? "Create a webhook, and its deliveries appear here when an event or a test is sent."
                      : "Deliveries appear here once an Owner or Admin creates a webhook.",
                    ...(onCreateWebhook && {
                      actionLabel: "Create webhook",
                      onAction: onCreateWebhook,
                    }),
                  }
                : {
                    icon: "webhooks",
                    title: "No deliveries yet",
                    // The server gives an Owner or Admin every delivery, and
                    // anyone else those of the selected workspace's keys.
                    description: canEdit
                      ? "Deliveries appear here when an event or a test is sent."
                      : "Deliveries about this workspace's keys appear here. An Owner or Admin sees every delivery.",
                    ...(onOpenEndpoints && {
                      actionLabel: "Send a test",
                      onAction: onOpenEndpoints,
                    }),
                  }
          }
        />
      )}

      {selectedId != null && !selectedDelivery && (
        <GatewayDetailDrawer
          open
          onClose={closeDelivery}
          title="Delivery details"
        >
          <GatewayEmptyState
            icon="webhooks"
            title={
              alreadyDelivered
                ? ALREADY_DELIVERED
                : isLoading
                  ? "Loading deliveries…"
                  : "Delivery outside this view"
            }
            description={
              alreadyDelivered
                ? "It may no longer match the current filters."
                : "This delivery is no longer in the loaded deliveries; it may be outside the filters or the newest 100."
            }
            actionLabel="Refresh deliveries"
            onAction={() => refetch?.()}
          />
        </GatewayDetailDrawer>
      )}
      {selectedDelivery && (
        <DeliveryDrawer
          key={selectedId}
          delivery={selectedDelivery}
          onClose={closeDelivery}
          onRetry={retry}
          retrying={retrySave.pending}
          retryTimedOut={retryTimedOut}
          alreadyDelivered={alreadyDelivered}
          canEdit={canEdit}
        />
      )}
    </>
  );
};

WebhookEventLog.propTypes = {
  webhooks: PropTypes.array,
  webhookId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  onWebhookChange: PropTypes.func,
  onOpenEndpoints: PropTypes.func,
  // Called with true while the tab shows its error or empty tile.
  onTileChange: PropTypes.func,
  // True once the webhooks have loaded and there are none.
  noWebhooks: PropTypes.bool,
  // Replaces the unfiltered empty tile while the first webhook is being read back.
  createReadbackStatus: PropTypes.shape({
    icon: PropTypes.string.isRequired,
    title: PropTypes.string.isRequired,
    description: PropTypes.string.isRequired,
    actionLabel: PropTypes.string,
    onAction: PropTypes.func,
  }),
  // Opens Create webhook; absent for people who cannot create one.
  onCreateWebhook: PropTypes.func,
};

export default WebhookEventLog;
