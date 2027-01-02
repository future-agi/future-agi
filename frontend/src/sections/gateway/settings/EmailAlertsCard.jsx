import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";

import ConfirmDialog from "../components/ConfirmDialog";
import EventTime from "../components/EventTime";
import { GatewayEmptyState, GatewayGrid } from "../components/frame";
import WhyDisabled from "../components/WhyDisabled";
import {
  GATEWAY_VIEWER_ALERTS_REASON,
  WORKSPACE_WRITE_ONLY,
} from "../constants/gatewayAdmin";
import { useGatewayReadOnly } from "../hooks/useGatewayReadOnly";
import LogStorageOffNotice from "../webhooks/LogStorageOffNotice";
import EmailAlertDialog from "./EmailAlertDialog";
import {
  CERTIFICATE_UNVERIFIED,
  EVENT_OPTIONS,
  deliveryUnconfirmed,
  testSeverity,
} from "./emailAlertEvents";
import {
  useDeleteEmailAlert,
  useEmailAlerts,
  useTestEmailAlert,
  useUpdateEmailAlert,
} from "./hooks/useEmailAlerts";
import { Glyph, SettingsPanel } from "./ui";

const PROVIDER_LABEL = { sendgrid: "SendGrid", resend: "Resend", smtp: "SMTP" };
const CENTRED_CELL = { display: "flex", alignItems: "center" };

// Two lines under the name: when it was last sent, and a failed delivery.
const ROW_HEIGHT = 64;

// AG Grid cells are block boxes; custom cells centre their content.
const Cell = ({ children }) => (
  <Box sx={{ display: "flex", alignItems: "center", height: 1, minWidth: 0 }}>
    {children}
  </Box>
);
Cell.propTypes = { children: PropTypes.node };

// The alert's name, when it was last sent, its last failed delivery and what is
// wrong with its mail server.
function NameCell({ data }) {
  const notes = [
    data.certificate_unverified && "Certificate not verified",
    data.delivery_unconfirmed && "Last email not confirmed",
  ].filter(Boolean);
  return (
    <Stack justifyContent="center" sx={{ height: 1, minWidth: 0 }}>
      <OverflowTooltip title={data.name}>
        <Typography typography="s1" fontWeight="fontWeightMedium" noWrap>
          {data.name}
        </Typography>
      </OverflowTooltip>
      <Typography typography="s3" color="text.secondary" noWrap>
        {data.last_triggered_at ? (
          <>
            Last sent <EventTime value={data.last_triggered_at} />
          </>
        ) : (
          "Never sent"
        )}
      </Typography>
      {data.last_error && (
        <OverflowTooltip title={data.last_error}>
          <Typography typography="s3" color="error.main" noWrap>
            Last delivery failed
            {data.last_error_at && (
              <>
                {" "}
                <EventTime value={data.last_error_at} />
              </>
            )}
            {`: ${data.last_error}`}
          </Typography>
        </OverflowTooltip>
      )}
      {notes.length > 0 && (
        <OverflowTooltip title={notes.join(". ")}>
          <Typography typography="s3" color="warning.main" noWrap>
            {notes.join(". ")}
          </Typography>
        </OverflowTooltip>
      )}
    </Stack>
  );
}
NameCell.propTypes = { data: PropTypes.object };

function RecipientsCell({ value }) {
  const list = value || [];
  if (!list.length) {
    return (
      <Cell>
        <Typography typography="s2" color="text.disabled">
          —
        </Typography>
      </Cell>
    );
  }
  const shown = list.slice(0, 2);
  const hidden = list.slice(shown.length);
  return (
    <Stack
      direction="row"
      gap={0.5}
      alignItems="center"
      sx={{ height: 1, minWidth: 0 }}
    >
      {shown.map((email) => (
        <OverflowTooltip key={email} title={email}>
          <Chip
            size="small"
            variant="outlined"
            label={email}
            sx={{ minWidth: 0 }}
          />
        </OverflowTooltip>
      ))}
      {hidden.length > 0 && (
        <CustomTooltip
          show
          placement="top"
          arrow
          title={
            <Stack sx={{ overflowWrap: "anywhere" }}>
              {hidden.map((email) => (
                <span key={email}>{email}</span>
              ))}
            </Stack>
          }
        >
          <Typography
            typography="s3"
            color="text.secondary"
            tabIndex={0}
            aria-label={`${hidden.length} more recipients: ${hidden.join(", ")}`}
            sx={{ flexShrink: 0, cursor: "default" }}
          >
            +{hidden.length}
          </Typography>
        </CustomTooltip>
      )}
    </Stack>
  );
}
RecipientsCell.propTypes = { value: PropTypes.array };

const EVENT_LABEL = Object.fromEntries(
  EVENT_OPTIONS.map(({ value, label }) => [value, label]),
);

function EventsCell({ value }) {
  const events = value || [];
  const count = `${events.length} event${events.length === 1 ? "" : "s"}`;
  if (!events.length) {
    return <Cell>{count}</Cell>;
  }
  return (
    <Cell>
      <CustomTooltip
        show
        placement="top"
        arrow
        title={
          <Stack>
            {events.map((event) => (
              <span key={event}>{EVENT_LABEL[event] || event}</span>
            ))}
          </Stack>
        }
      >
        <Typography
          typography="s2"
          tabIndex={0}
          aria-label={`${count}: ${events.map((event) => EVENT_LABEL[event] || event).join(", ")}`}
          sx={{ cursor: "default" }}
        >
          {count}
        </Typography>
      </CustomTooltip>
    </Cell>
  );
}
EventsCell.propTypes = { value: PropTypes.array };

// Turns the alert on or off: an alert that is off sends no email.
function ActiveCell({ data, context }) {
  return (
    <Cell>
      <WhyDisabled reason={context.readOnly}>
        <Switch
          size="small"
          checked={data.is_active !== false}
          disabled={Boolean(context.readOnly)}
          onChange={() => context.onToggle(data)}
          inputProps={{ "aria-label": `${data.name} active` }}
        />
      </WhyDisabled>
    </Cell>
  );
}
ActiveCell.propTypes = { data: PropTypes.object, context: PropTypes.object };

// Send test delivers one email to the alert's recipients through its stored
// provider now, without spending its cooldown; Edit and Delete change it
// (Delete asks first).
function RowActions({ data, context }) {
  // A disabled button takes no tooltip: the row's own says why.
  return (
    <WhyDisabled reason={context.readOnly}>
      <Stack direction="row" gap={0.5} alignItems="center" sx={{ height: 1 }}>
        <Button
          size="small"
          variant="outlined"
          onClick={() => context.onTest(data)}
          disabled={context.testing || Boolean(context.readOnly)}
          aria-label={`Send a test email for ${data.name}`}
          sx={{ whiteSpace: "nowrap" }}
        >
          Send test
        </Button>
        <Tooltip title={context.readOnly ? "" : "Edit"}>
          <IconButton
            size="small"
            aria-label={`Edit ${data.name}`}
            disabled={Boolean(context.readOnly)}
            onClick={() => context.onEdit(data)}
          >
            <Glyph name="edit" />
          </IconButton>
        </Tooltip>
        <Tooltip title={context.readOnly ? "" : "Delete"}>
          <IconButton
            size="small"
            aria-label={`Delete ${data.name}`}
            disabled={Boolean(context.readOnly)}
            onClick={() => context.onDelete(data)}
          >
            <Glyph name="delete" />
          </IconButton>
        </Tooltip>
      </Stack>
    </WhyDisabled>
  );
}
RowActions.propTypes = { data: PropTypes.object, context: PropTypes.object };

const COLUMNS = [
  {
    field: "name",
    headerName: "Name",
    minWidth: 200,
    flex: 1.4,
    cellRenderer: NameCell,
  },
  {
    field: "recipients",
    headerName: "Recipients",
    minWidth: 220,
    flex: 1.6,
    sortable: false,
    cellRenderer: RecipientsCell,
  },
  {
    field: "events",
    headerName: "Events",
    minWidth: 124,
    flex: 0.6,
    comparator: (a, b) => (a || []).length - (b || []).length,
    cellRenderer: EventsCell,
  },
  {
    field: "provider",
    headerName: "Provider",
    minWidth: 134,
    flex: 0.6,
    valueFormatter: ({ value }) => PROVIDER_LABEL[value] || value || "—",
    cellStyle: CENTRED_CELL,
  },
  {
    field: "is_active",
    headerName: "Active",
    minWidth: 110,
    width: 110,
    pinned: "right",
    cellRenderer: ActiveCell,
  },
  {
    colId: "actions",
    headerName: "",
    width: 184,
    sortable: false,
    resizable: false,
    pinned: "right",
    cellRenderer: RowActions,
  },
];

// Email alerts on Gateway settings > General: the gateway sends an alert's
// events to its recipients through its email provider, at most once per
// cooldown. Add one, switch it on or off, edit it, send a test or delete it.
// A Member may do all of it; the server refuses a Viewer.
export default function EmailAlertsCard() {
  const {
    data: alerts = [],
    isLoading,
    isError,
    error,
    refetch,
  } = useEmailAlerts();
  const { mutate: updateAlert } = useUpdateEmailAlert();
  const { mutate: deleteAlert, isPending: deleting } = useDeleteEmailAlert();
  // The alert a row asked to delete, until the person confirms. Its name
  // stays in the window while that closes.
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const { mutate: testAlert, isPending: testing } = useTestEmailAlert();
  // Why the controls are off for a Viewer of the organization: the server
  // refuses their change (GATEWAY_SETTINGS_WRITE_PERMISSION).
  const readOnly = useGatewayReadOnly() ? WORKSPACE_WRITE_ONLY : null;
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingAlert, setEditingAlert] = useState(null);
  // The list says whether a Temporal worker is there to send event emails;
  // without one, events are queued but no email goes out.
  const noWorker = alerts.some(
    (alert) => alert.delivery_worker_available === false,
  );

  const unverified = alerts.filter((alert) => alert.certificate_unverified);
  const unconfirmed = alerts.filter((alert) => alert.delivery_unconfirmed);

  const openDialog = (alert) => {
    setEditingAlert(alert);
    setDialogOpen(true);
  };

  const sendTest = (alert) =>
    testAlert(
      { id: alert.id },
      {
        onSuccess: (data) =>
          enqueueSnackbar(
            data?.result?.message || data?.message || "Test email sent",
            { variant: testSeverity(data) },
          ),
        onError: (err) =>
          enqueueSnackbar(
            getGatewayAuthenticationErrorMessage(err) ||
              err?.message ||
              err?.response?.data?.message ||
              "The test email failed",
            { variant: "error" },
          ),
      },
    );

  return (
    <>
      <SettingsPanel
        flat
        title="Email alerts"
        description="Emails your team gets when budgets, errors, guardrails or thresholds fire on this gateway."
        testId="gateway-email-alerts"
        actions={
          !isError &&
          (isLoading || alerts.length > 0) && (
            <WhyDisabled reason={readOnly}>
              <Button
                size="small"
                variant="contained"
                color="primary"
                startIcon={<Glyph name="add" />}
                disabled={Boolean(readOnly)}
                onClick={() => openDialog(null)}
              >
                Add alert
              </Button>
            </WhyDisabled>
          )
        }
      >
        {readOnly && (
          <Typography typography="s2" color="text.secondary" sx={{ mb: 1.5 }}>
            {GATEWAY_VIEWER_ALERTS_REASON}
          </Typography>
        )}
        {noWorker && (
          <Alert
            severity="warning"
            sx={{ mb: 1.5 }}
            data-testid="gateway-email-alerts-no-worker"
          >
            No Temporal worker is sending alert emails, so events send none
            (Send test still works). Start Temporal and a worker for the default
            queue.
          </Alert>
        )}
        {alerts.length > 0 && (
          <Box sx={{ mb: 1.5, "&:empty": { display: "none" } }}>
            <LogStorageOffNotice testId="gateway-email-alerts-log-storage-off">
              Request logging is off, so requests, errors, guardrails and
              budgets send no emails. Send test still works.
            </LogStorageOffNotice>
          </Box>
        )}
        {unverified.length > 0 && (
          <Alert
            severity="warning"
            sx={{ mb: 1.5, overflowWrap: "anywhere" }}
            data-testid="gateway-email-alerts-certificate"
          >
            {unverified.map((alert) => alert.name).join(", ")}:{" "}
            {CERTIFICATE_UNVERIFIED}
          </Alert>
        )}
        {unconfirmed.map((alert) => (
          <Alert
            key={alert.id}
            severity="warning"
            sx={{ mb: 1.5, overflowWrap: "anywhere" }}
          >
            {alert.name}: {deliveryUnconfirmed(alert.provider)}
          </Alert>
        ))}
        {isLoading && <ContentSkeleton rows={3} label="Loading email alerts" />}
        {!isLoading && isError && (
          <Alert
            severity="error"
            action={
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => refetch?.()}
              >
                Try again
              </Button>
            }
          >
            {getGatewayAuthenticationErrorMessage(error) ||
              "Couldn't load email alerts."}
          </Alert>
        )}
        {!isLoading && !isError && alerts.length === 0 && (
          <GatewayEmptyState
            icon="settings"
            actionLabel={readOnly ? undefined : "Add alert"}
            onAction={readOnly ? undefined : () => openDialog(null)}
            title="No email alerts configured"
            description="Set up email alerts to get notified about budget overages, errors, guardrail triggers, and more."
          />
        )}
        {!isLoading && !isError && alerts.length > 0 && (
          <GatewayGrid
            rowData={alerts}
            columnDefs={COLUMNS}
            stateKey="gateway-email-alerts"
            getRowId={(params) => String(params.data.id)}
            height={alerts.length * ROW_HEIGHT + 42}
            rowHeight={ROW_HEIGHT}
            context={{
              readOnly,
              onTest: sendTest,
              testing,
              onEdit: openDialog,
              onToggle: (alert) =>
                updateAlert(
                  { id: alert.id, is_active: !alert.is_active },
                  {
                    onError: (err) => {
                      if (!alert.is_active && err?.statusCode === 400) {
                        openDialog(alert);
                      }
                    },
                  },
                ),
              onDelete: (alert) => {
                setDeleteTarget(alert);
                setDeleteOpen(true);
              },
            }}
          />
        )}
      </SettingsPanel>

      <EmailAlertDialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        alert={editingAlert}
      />
      {/* A refused delete shows the app's error message; the window stays
          open for another try. */}
      <ConfirmDialog
        open={deleteOpen}
        onClose={() => setDeleteOpen(false)}
        title="Delete email alert?"
        message={`${deleteTarget?.name || "This alert"} stops sending emails, and this cannot be undone.`}
        confirmLabel="Delete alert"
        confirmColor="error"
        isLoading={Boolean(deleting)}
        onConfirm={() =>
          deleteAlert(deleteTarget.id, {
            onSuccess: () => {
              enqueueSnackbar("Email alert deleted", { variant: "success" });
              setDeleteOpen(false);
            },
          })
        }
      />
    </>
  );
}
