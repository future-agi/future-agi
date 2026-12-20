import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useQueryClient } from "@tanstack/react-query";
import {
  createTopicAlert,
  refreshAlerts,
  useTopicAlerts,
} from "src/sections/topics/explore/api/alertsApi";
import {
  CHECKED_EVERY,
  MONITOR_TYPE,
  createAlert,
  monitorPayload,
  sameTopicAlert,
  topicAlertPayload,
} from "./whyAlerts";

// The confirm step for an alert made from an explanation: what it creates,
// how often it is checked, and Create. A toast confirms it, with a way to
// Alerts, where the alert's channels are set. A topic's alert is Topics' own
// (also listed in Alerts): it asks where to send a new one, and says when
// it changes the alert the topic already has for the same condition.

const FALLBACK = "Couldn't create this alert.";

// A refusal for the plan's limit is already shown by the app's own toast.
const toastedAlready = (error) =>
  Boolean(error?.upgrade_required ?? error?.response?.data?.upgrade_required);

// An address with one @ and a dot after it; the server checks it too.
const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

function useOnScreen() {
  // Whether the form is still on screen: a save that answers after it has
  // gone closes nothing, so it never closes a drawer opened since.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  return mounted;
}

function toastSaved(verb, name, navigate) {
  enqueueSnackbar(`Alert ${verb}: ${name}`, {
    variant: "success",
    action: () => (
      <Button
        color="inherit"
        size="small"
        onClick={() => navigate(paths.dashboard.alerts)}
      >
        View in Alerts
      </Button>
    ),
  });
}

function FormButtons({ ready, onClose, submitLabel }) {
  return (
    <Stack direction="row" gap={1} justifyContent="flex-end">
      <Button variant="outlined" color="inherit" size="small" onClick={onClose}>
        Cancel
      </Button>
      <Button
        type="submit"
        variant="contained"
        color="primary"
        size="small"
        disabled={!ready}
      >
        {submitLabel}
      </Button>
    </Stack>
  );
}

FormButtons.propTypes = {
  ready: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  submitLabel: PropTypes.string.isRequired,
};

function TopicAlertForm({ plan, projectId, onClose }) {
  const navigate = useNavigate();
  const { user } = useSafeAuthContext();
  const queryClient = useQueryClient();
  const alerts = useTopicAlerts(projectId, plan.monitor.topicId);
  const [recipient, setRecipient] = useState(user?.email ?? "");
  const [busy, setBusy] = useState(false);
  const mounted = useOnScreen();
  const existing = sameTopicAlert(plan, alerts.data?.alerts);
  const email = recipient.trim();
  // The topic's alerts are read first, so a save never changes one unseen.
  const known = alerts.isSuccess;
  const ready =
    !busy &&
    Boolean(projectId) &&
    known &&
    (Boolean(existing) || EMAIL.test(email));

  const submit = async (event) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    try {
      // An alert already watching this keeps where it sends.
      await createTopicAlert(
        topicAlertPayload(plan, {
          projectId,
          emails: existing ? [] : [email],
        }),
      );
      // The lists refresh behind the toast: the drawer confirms and closes
      // on the save itself, not once every Topics read has come back, so it
      // never offers to update the alert it just made.
      refreshAlerts(queryClient, projectId);
      toastSaved(existing ? "updated" : "created", plan.name, navigate);
      if (mounted.current) onClose();
    } catch (error) {
      if (!toastedAlready(error)) {
        enqueueSnackbar(actionErrorMessage(error, { fallback: FALLBACK }), {
          variant: "error",
        });
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Stack component="form" gap={2} onSubmit={submit}>
      <Stack gap={0.5}>
        <Typography variant="s1" data-testid="why-alert-name">
          {plan.name}
        </Typography>
        <Typography variant="s3" sx={{ color: "text.secondary" }}>
          {plan.checked}
        </Typography>
      </Stack>
      {alerts.isError && (
        <Typography variant="s1" sx={{ color: "text.secondary" }}>
          {"Couldn't read this topic's alerts. Try again in a moment."}
        </Typography>
      )}
      {existing && (
        <Typography
          variant="s1"
          sx={{ color: "text.secondary" }}
          data-testid="why-alert-replaces"
        >
          {`This topic already has this alert, “${existing.name}”. Saving changes it to this one; it keeps sending where it does.`}
        </Typography>
      )}
      {known && !existing && (
        <TextField
          label="Email recipient"
          type="email"
          size="small"
          required
          value={recipient}
          onChange={(event) => setRecipient(event.target.value)}
          helperText="Where the alert is sent."
        />
      )}
      <FormButtons
        ready={ready}
        onClose={onClose}
        submitLabel={existing ? "Update alert" : "Create alert"}
      />
    </Stack>
  );
}

TopicAlertForm.propTypes = {
  plan: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};

function AlertForm({ plan, projectId, onClose }) {
  const navigate = useNavigate();
  const { currentOrganizationId } = useOrganization();
  const [busy, setBusy] = useState(false);
  const mounted = useOnScreen();
  const ready = !busy && Boolean(projectId);

  const submit = async (event) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    try {
      await createAlert(
        monitorPayload(plan, {
          projectId,
          organizationId: currentOrganizationId,
        }),
      );
      toastSaved("created", plan.name, navigate);
      if (mounted.current) onClose();
    } catch (error) {
      if (!toastedAlready(error)) {
        enqueueSnackbar(actionErrorMessage(error, { fallback: FALLBACK }), {
          variant: "error",
        });
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Stack component="form" gap={2} onSubmit={submit}>
      <Stack gap={0.5}>
        <Typography variant="s1" data-testid="why-alert-name">
          {plan.name}
        </Typography>
        <Typography variant="s3" sx={{ color: "text.secondary" }}>
          {plan.checked ?? CHECKED_EVERY[plan.every]}
        </Typography>
      </Stack>
      <FormButtons ready={ready} onClose={onClose} submitLabel="Create alert" />
    </Stack>
  );
}

AlertForm.propTypes = {
  plan: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};

export default function AlertDrawer({ open, plan, projectId, onClose }) {
  const shown = open && Boolean(plan);
  const titleId = useId();
  // Each opening gets its own form, also one opened again while the last is
  // still sliding shut.
  const [opening, setOpening] = useState({ count: 0, shown: false });
  if (opening.shown !== shown) {
    setOpening({ count: opening.count + (shown ? 1 : 0), shown });
  }
  const Form =
    plan?.monitor?.type === MONITOR_TYPE.TOPIC ? TopicAlertForm : AlertForm;
  return (
    <SideDrawer
      open={shown}
      onClose={onClose}
      size="sm"
      PaperProps={{ "aria-labelledby": titleId }}
    >
      {plan && (
        <Stack gap={2} sx={{ p: 3 }} data-testid="why-alert-drawer">
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            gap={1}
          >
            <Typography id={titleId} variant="m1" component="h2">
              {plan.label}
            </Typography>
            <IconButton aria-label="Close" onClick={onClose}>
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Stack>
          <Form
            key={opening.count}
            plan={plan}
            projectId={projectId}
            onClose={onClose}
          />
        </Stack>
      )}
    </SideDrawer>
  );
}

AlertDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  /** alertPlan(explanation): the alert to create, or null. */
  plan: PropTypes.object,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
