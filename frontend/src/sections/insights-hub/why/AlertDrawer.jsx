import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Button, Drawer, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useOrganization } from "src/contexts/OrganizationContext";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { CHECKED_EVERY, createAlert, monitorPayload } from "./whyAlerts";

// The confirm step for an alert made from an explanation: what it creates,
// how often it is checked, and Create. A toast confirms it, with a way to
// Alerts, where the alert's channels are set.

const FALLBACK = "Couldn't create this alert.";

// A refusal for the plan's limit is already shown by the app's own toast.
const toastedAlready = (error) =>
  Boolean(error?.upgrade_required ?? error?.response?.data?.upgrade_required);

function AlertForm({ plan, projectId, onClose }) {
  const navigate = useNavigate();
  const { currentOrganizationId } = useOrganization();
  const [busy, setBusy] = useState(false);
  // Whether this form is still on screen: a create that answers after it has
  // gone closes nothing, so it never closes a drawer opened since.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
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
      enqueueSnackbar(`Alert created: ${plan.name}`, {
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
          {CHECKED_EVERY[plan.every]}
        </Typography>
      </Stack>
      <Stack direction="row" gap={1} justifyContent="flex-end">
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          onClick={onClose}
        >
          Cancel
        </Button>
        <Button
          type="submit"
          variant="contained"
          color="primary"
          size="small"
          disabled={!ready}
        >
          Create alert
        </Button>
      </Stack>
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
  const covered = useDrawerCovered(open);
  const titleId = useId();
  // Each opening gets its own form, also one opened again while the last is
  // still sliding shut.
  const [opening, setOpening] = useState({ count: 0, shown: false });
  if (opening.shown !== shown) {
    setOpening({ count: opening.count + (shown ? 1 : 0), shown });
  }
  return (
    <Drawer
      anchor="right"
      open={shown}
      onClose={onClose}
      sx={coveredDrawerSx(covered)}
      PaperProps={{
        role: "dialog",
        "aria-modal": true,
        "aria-labelledby": titleId,
        sx: { width: { xs: "100%", sm: 400 }, maxWidth: "100%" },
      }}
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
          <AlertForm
            key={opening.count}
            plan={plan}
            projectId={projectId}
            onClose={onClose}
          />
        </Stack>
      )}
    </Drawer>
  );
}

AlertDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  /** alertPlan(explanation): the alert to create, or null. */
  plan: PropTypes.object,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
