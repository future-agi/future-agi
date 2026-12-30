import React, { useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Drawer from "@mui/material/Drawer";
import IconButton from "@mui/material/IconButton";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useNavigate } from "react-router-dom";

import ReauthNotice from "src/sections/omega/shared/reauth/ReauthNotice";
import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";
import { useOmegaProducts } from "src/sections/omega/shell/useOmegaProducts";

import { isMade, makeErrorText, useMakeOnce } from "../api/makeOnce";
import { useEnvironments, useScope } from "../api/queries";
import useLinkNotice from "../components/useLinkNotice";
import ShowAsCode from "../../code/ShowAsCode";
import { sandboxCreateRequest } from "../../code/sandboxRequests";
import SandboxIcon from "../components/SandboxIcon";
import BillingWay from "../components/BillingWay";
import {
  CUSTOM_SIZE,
  LIMIT_FIELDS,
  buildCreatePayload,
  findSize,
  findTemplate,
  initialForm,
  sizeSummary,
  validateForm,
} from "../lib/createForm";
import { sandboxPath, sandboxSettingsHref } from "../lib/links";
import { networkRefusalText, networkSummary } from "../lib/networkPolicy";
import { CREATE_BLOCKED_LINE } from "../lib/offerCopy";
import CreateBlockedPanel from "./CreateBlockedPanel";
import CreateSandboxForm from "./CreateSandboxForm";

const BLOCKED_CREATE_REASON = {
  size: "Create is off until a size is available to use.",
  template: "Create is off until a template is available to use.",
};

// Empty markers are absent. A nonempty marker with unrecognized scope still
// blocks, but must not be interpreted as evidence for a specific repair.
function creationMarker(refusal) {
  if (
    refusal == null ||
    refusal === "" ||
    (typeof refusal === "object" && Object.keys(refusal).length === 0)
  ) {
    return null;
  }
  return refusal;
}

function hasFormCaps(caps) {
  const { idleTtlSeconds, limits, images, networkModes, sizes, templates } =
    caps ?? {};
  const id = (value) => typeof value === "string" && value.trim().length > 0;
  const rows = (items) =>
    items == null ||
    (Array.isArray(items) && items.every((item) => id(item?.id)));
  const bounds = (min, fallback, max) =>
    [min, fallback, max].every(
      (value) => Number.isFinite(value) && value > 0,
    ) &&
    min <= fallback &&
    fallback <= max;
  return (
    Array.isArray(images) &&
    images.every(id) &&
    Array.isArray(networkModes) &&
    networkModes.includes("none") &&
    rows(sizes) &&
    rows(templates) &&
    bounds(idleTtlSeconds?.min, idleTtlSeconds?.default, idleTtlSeconds?.max) &&
    LIMIT_FIELDS.every(({ key }) =>
      bounds(limits?.min?.[key], limits?.default?.[key], limits?.max?.[key]),
    )
  );
}

/** Guard input only; the legacy banner and drawer still receive the raw caps. */
// eslint-disable-next-line react-refresh/only-export-components
export function createCapsStatus(caps) {
  return {
    marker: creationMarker(caps?.createRefusal),
    formUsable: hasFormCaps(caps),
  };
}

/** Right-hand drawer that creates one sandbox within the provider's caps. */
export default function CreateSandboxDrawer({
  open,
  caps,
  initialImage = null,
  onClose,
  onCreated,
  onCheckAgain,
}) {
  const navigate = useNavigate();
  const scope = useScope();
  // Only hosted Future AGI charges for a sandbox by the hour.
  const { isHosted } = useOmegaProducts();
  const titleId = useId();
  const createReasonId = useId();
  const { marker: refusal, formUsable } = createCapsStatus(caps);
  const refused = refusal !== null;
  const submitBlocked = refused || !formUsable;
  // A marker-only refresh still blocks submit but has no form fields to show.
  // The legacy panel does not need the bounds used to admit an ordinary form.
  const canRenderRefusal =
    refused &&
    Array.isArray(caps?.images) &&
    Array.isArray(caps?.networkModes) &&
    Boolean(caps?.idleTtlSeconds) &&
    [caps.sizes, caps.templates].every(
      (items) =>
        items == null || (Array.isArray(items) && items.every(Boolean)),
    );
  const [draft, setDraft] = useState(null);
  const form =
    draft ?? (formUsable && !refused ? initialForm(caps, initialImage) : null);
  const [errors, setErrors] = useState({});
  // Read when the drawer opens: the Environment source shows only when the
  // workspace has a container environment to start from.
  const environments = useEnvironments(open);
  const notify = useLinkNotice();
  const create = useMakeOnce(
    (api, payload, sent) => api.create(payload, sent),
    {
      isForm: true,
      onMade: (sandbox, { here }) => {
        if (here) onCreated(sandbox);
        else
          notify(`${sandbox.name} is ready`, {
            link: "Open it",
            to: sandboxPath(sandbox.id),
            variant: "success",
          });
      },
    },
  );

  const note = useReauthNote(create.error, "Press Launch Sandbox to send it.");

  useEffect(() => {
    if (open) {
      setDraft(submitBlocked ? null : initialForm(caps, initialImage));
      setErrors({});
      create.reset();
    }
    // Reset when the drawer opens or its preselected image changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialImage]);

  const change = (patch) => {
    setDraft((current) => ({ ...(current ?? form), ...patch }));
    setErrors((current) => {
      const next = { ...current };
      Object.keys(patch).forEach((key) => delete next[key]);
      return next;
    });
  };

  // While the form shows refusals, the footer must not describe a sandbox the
  // button will not create (such as "3 vCPU · 6000 MB" next to
  // fields refusing exactly those values). Only refusals that still apply to
  // the form as it is now count: one left over from another source does not.
  // Custom limits are checked as they are typed (their range and the chosen
  // template's minimum), not only on submit (otherwise "5 vCPU ·
  // 32 MB" could show with Create enabled).
  const stillRefused = submitBlocked ? {} : validateForm(form, caps);
  const shown = { ...errors };
  if (form?.size === CUSTOM_SIZE) {
    LIMIT_FIELDS.forEach(({ key }) => {
      if (stillRefused[key]) shown[key] = stillRefused[key];
    });
  }
  const invalid = Object.keys(shown).some((key) => stillRefused[key]);

  const submit = (event) => {
    event.preventDefault();
    if (submitBlocked) return;
    const found = validateForm(form, caps);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    create.press(buildCreatePayload(form, caps));
  };

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={create.isPending ? undefined : onClose}
      PaperProps={{
        ...(refused && {
          role: "dialog",
          "aria-modal": true,
          "aria-labelledby": titleId,
        }),
        sx: {
          width: { xs: "100%", sm: refused ? 480 : 560 },
          bgcolor: "background.paper",
          ...(refused && {
            borderLeft: { sm: "1px solid" },
            borderColor: "border.default",
          }),
        },
      }}
    >
      <Box
        component="form"
        noValidate
        onSubmit={submit}
        data-testid="create-sandbox-drawer"
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 1.5,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box>
            {/* The design system's sheet title: m1 at 600. */}
            <Typography
              variant="m1"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
              id={refused ? titleId : undefined}
            >
              New sandbox
            </Typography>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={refused ? { textWrap: "balance" } : undefined}
            >
              A container of its own, with files, snapshots and an idle timeout.
            </Typography>
          </Box>
          <IconButton
            aria-label="Close"
            onClick={onClose}
            disabled={create.isPending}
            size="small"
          >
            <SandboxIcon name="close" />
          </IconButton>
        </Box>
        <Box
          sx={{
            flex: 1,
            overflowY: "auto",
            px: 2.5,
            py: 2.5,
          }}
        >
          {canRenderRefusal && (
            <CreateBlockedPanel
              key={scope}
              caps={caps}
              primary={open}
              onSection={(section) => navigate(sandboxSettingsHref(section))}
              onCheckAgain={onCheckAgain}
            />
          )}
          {!submitBlocked && (
            <>
              <CreateSandboxForm
                caps={caps}
                form={form}
                errors={shown}
                onChange={change}
                showRate={isHosted}
                environments={{
                  data: environments.data,
                  isLoading: environments.isLoading,
                  error: environments.error,
                }}
              />
              {/* The request Create would send for the form as it is now. */}
              <Box sx={{ mt: 3 }}>
                <ShowAsCode
                  request={sandboxCreateRequest(form, caps)}
                  blockedText="Complete or fix the fields above to see the request Create would send."
                  testId="create-show-as-code"
                />
              </Box>
            </>
          )}
        </Box>
        <Box
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {/* The page's own strip is behind the drawer. */}
          {!create.error && <ReauthNotice testId="create-reauth" />}
          {create.error && (
            <Alert
              severity={isMade(create.error) ? "info" : "error"}
              sx={{ mb: 1.5 }}
              data-testid="create-error"
              action={note?.action}
            >
              {note?.text ??
                networkRefusalText(create.error) ??
                makeErrorText(create.error, {
                  what: "The sandbox",
                  where: "the list of sandboxes",
                })}
              <BillingWay error={create.error} testId="create-error-plans" />
            </Alert>
          )}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "flex-end",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            {submitBlocked ? (
              <Typography
                id={createReasonId}
                typography="s2"
                color="text.secondary"
                sx={{ mr: "auto", flex: "1 1 12ch" }}
              >
                {canRenderRefusal
                  ? BLOCKED_CREATE_REASON[refusal.field] ||
                    "Create is off until sandbox creation is available."
                  : CREATE_BLOCKED_LINE}
              </Typography>
            ) : (
              <Typography
                typography="s2"
                color={invalid ? "error.main" : "text.secondary"}
                data-testid="create-summary"
                sx={{ mr: "auto", minWidth: 0 }}
              >
                {invalid
                  ? "Fix the highlighted fields to create this sandbox."
                  : summary(form, caps)}
              </Typography>
            )}
            <Button
              color="inherit"
              onClick={onClose}
              disabled={create.isPending}
            >
              Cancel
            </Button>
            <LoadingButton
              type="submit"
              variant={refused ? "outlined" : "contained"}
              color="primary"
              loading={create.isPending}
              disabled={submitBlocked}
              aria-describedby={submitBlocked ? createReasonId : undefined}
              data-testid="create-submit"
            >
              Launch Sandbox
            </LoadingButton>
          </Box>
        </Box>
      </Box>
    </Drawer>
  );
}

/** "Base · Small, 0.5 vCPU · 1 GB · network off": what the button will create. */
function summary(form, caps) {
  const parts = [];
  if (form.source === "catalog") {
    const template = findTemplate(caps, form.template);
    if (template) parts.push(template.name);
  } else if (form.source === "image" && form.image) {
    parts.push(form.image.split("/").pop());
  }
  if (form.size === CUSTOM_SIZE) {
    parts.push(`${form.cpus} vCPU · ${form.memoryMb} MiB`);
  } else {
    const size = findSize(caps, form.size);
    if (size) parts.push(`${size.label}, ${sizeSummary(size)}`);
  }
  parts.push(networkSummary(form));
  return parts.join(" · ");
}

CreateSandboxDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  caps: PropTypes.object,
  initialImage: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  onClose: PropTypes.func.isRequired,
  onCreated: PropTypes.func.isRequired,
  /** A refusal's Check again (admin): reads the list and settings again. */
  onCheckAgain: PropTypes.func,
};
