/* eslint-disable react-refresh/only-export-components */
import React, {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Typography from "@mui/material/Typography";
import { keyframes } from "@mui/material/styles";
import { useSnackbar } from "notistack";
import { useInRouterContext } from "react-router-dom";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import Iconify from "src/components/iconify";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";

import { sandboxSettingsHref } from "../lib/links";
import { offRequestText } from "../lib/offStateCopy";
import { isSandboxesOff } from "../lib/offerCopy";
import { recoveryCopy } from "../lib/recovery";
import OffDiagnostic from "./OffDiagnostic";
import {
  COPY_ACTIONS,
  WORKSPACE_ADMIN,
  workspaceAdminWho,
} from "../lib/recipients";

const COPIED_MS = 3000;
const COPIED_LABEL = "Copied";
const CHECK_LABEL = "Check again";
const CHECKING_LABEL = "Checking…";

// Every button here runs without MUI's ripple (`disableRipple`): its press
// ripple and its pulsing focus ripple paint `currentColor` over the button.
// Keyboard focus is shown only by the design system's focus-visible
// outline, the same token the theme uses (border.focus).
export const focusRing = {
  "&.Mui-focusVisible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

/**
 * The theme puts an end icon's 6px gap on its right, which leaves it touching
 * the label; this moves the gap to the label's side, as a start icon has it.
 */
export const endIconGap = {
  "& .MuiButton-endIcon": { ml: 0.75, mr: 0 },
};

/**
 * On a touch screen, `:hover` sticks to whatever was last tapped, so the
 * theme's hover fill stays on the button after a tap. Where nothing can hover
 * (`hover: none`), hovering looks like the outlined button at rest.
 */
export const outlinedAtRestOnTouch = (
  theme,
  border = theme.palette.border.default,
) => ({
  "@media (hover: none)": {
    "&:hover": {
      backgroundColor: theme.palette.background.paper,
      borderColor: `${border} !important`,
    },
  },
});

/**
 * A button label whose width never changes: every label it can show sits
 * hidden in the same grid cell, so the button is always as wide as the
 * longest of them, whichever one shows.
 */
function SteadyLabel({ label, labels, alignStart = false }) {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-grid",
        textAlign: alignStart ? "start" : undefined,
      }}
    >
      <Box component="span" sx={{ gridArea: "1 / 1" }}>
        {label}
      </Box>
      {labels.map((each) => (
        <Box
          key={each}
          component="span"
          aria-hidden="true"
          data-testid="label-sizer"
          sx={{ gridArea: "1 / 1", visibility: "hidden" }}
        >
          {each}
        </Box>
      ))}
    </Box>
  );
}

SteadyLabel.propTypes = {
  label: PropTypes.string.isRequired,
  labels: PropTypes.arrayOf(PropTypes.string).isRequired,
  alignStart: PropTypes.bool,
};

/**
 * The design system's outlined secondary button at rest (the theme's own
 * values for it), stated here so its busy (disabled) state can keep it. Its
 * icon takes the label's colour (the theme's is a dimmer grey): the still
 * arrow and the busy spinner that replaces it come from that one value, so
 * the icon never changes colour between the two.
 */
const outlinedAtRest = (theme) => {
  const icon = {
    color: "inherit",
    "& .svg-color, & svg": { color: "inherit" },
  };
  return {
    color: theme.palette.text.primary,
    backgroundColor: theme.palette.background.paper,
    borderColor: `${theme.palette.border.default} !important`,
    "& .MuiButton-startIcon, & .MuiButton-endIcon": icon,
  };
};

/** Keep the last answered check; hide the result while the next check runs. */
export function useCheckedJustNow() {
  const [result, setResult] = useState({ checked: false, checkedAt: null });
  return {
    ...result,
    onChecking: () => setResult((last) => ({ ...last, checked: false })),
    onChecked: () => setResult({ checked: true, checkedAt: new Date() }),
  };
}

export function useWorkspaceName() {
  const workspace = useWorkspace();
  return (
    workspace?.currentWorkspaceDisplayName ||
    workspace?.currentWorkspaceName ||
    null
  );
}

/** The exact text and its intended recipient, shown before copying. */
export function RequestPreview({ recipient, text, label = "Request preview" }) {
  return (
    <Box
      role="group"
      aria-label={label}
      sx={{ width: 1, minWidth: 0, maxWidth: "60ch", textAlign: "left" }}
    >
      <Typography
        component="p"
        variant="s3"
        color="text.secondary"
        sx={{ mb: 0.5, overflowWrap: "anywhere" }}
      >
        For: {recipient}
      </Typography>
      <Typography
        component="p"
        variant="s2"
        color="text.primary"
        sx={{
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          borderRadius: 1,
          p: 1.25,
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
        }}
      >
        {text}
      </Typography>
    </Box>
  );
}

RequestPreview.propTypes = {
  recipient: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
  label: PropTypes.string,
};

export function CheckResult({ result, testId }) {
  if (!result) return null;
  const { title, checked, cause, next } = result;
  return (
    <Box
      role="status"
      aria-live="polite"
      data-testid={testId}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1,
        maxWidth: "60ch",
        textAlign: "left",
      }}
    >
      <Iconify
        icon="solar:danger-triangle-linear"
        width={16}
        aria-hidden="true"
        sx={{ color: "status.warning.fg", flexShrink: 0 }}
      />
      <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
        <Typography
          component="p"
          variant="s2"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {title}
        </Typography>
        <Typography component="p" variant="s2" color="text.secondary">
          {checked}
        </Typography>
        <Typography component="p" variant="s2" color="text.secondary">
          {cause}
        </Typography>
        <Typography component="p" variant="s2" color="text.secondary">
          {next}
        </Typography>
      </Box>
    </Box>
  );
}

CheckResult.propTypes = {
  result: PropTypes.shape({
    title: PropTypes.string.isRequired,
    checked: PropTypes.string.isRequired,
    cause: PropTypes.string.isRequired,
    next: PropTypes.string.isRequired,
  }),
  testId: PropTypes.string,
};

const requestText = (request, name, hasReason) =>
  request ? request(name) : offRequestText(name, { hasReason });

/**
 * A member's next step: copy a short request to send to their admin.
 * `request(workspaceName)` writes it; by default it asks for a sandbox host,
 * or with `hasReason` for a check. `label` and `toast` name the recipient
 * using COPY_ACTIONS; `contained` makes this the view's primary button.
 */
export function CopyRequest({
  hasReason = false,
  request,
  label = COPY_ACTIONS.workspaceRequest.label,
  toast = COPY_ACTIONS.workspaceRequest.toast,
  contained = false,
  recipient,
  preview = false,
  sx,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const name = useWorkspaceName();
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const previewText = useMemo(
    () => (preview ? requestText(request, name, hasReason) : null),
    [preview, request, name, hasReason],
  );
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(
        preview ? previewText : requestText(request, name, hasReason),
      );
      enqueueSnackbar(
        <Typography
          component="span"
          variant="s2"
          sx={{ overflowWrap: "anywhere" }}
        >
          {toast}
        </Typography>,
        // Deduplicate by the confirmation text rather than element identity.
        // Keep Dismiss on the same row and let only the message wrap.
        {
          key: `sandboxes-copy:${toast}`,
          variant: "success",
          style: { flexWrap: "nowrap" },
        },
      );
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), COPIED_MS);
    } catch {
      enqueueSnackbar("Couldn't copy the request", { variant: "error" });
    }
  };
  // Icon and label are one group, centred in a cell as wide as the widest
  // group (every state sits hidden in the same cell), so the button never
  // changes width and the icon never sits pinned to one side.
  const group = (icon, label, color) => (
    <>
      <Iconify icon={icon} width={16} sx={color ? { color } : undefined} />
      <span>{label}</span>
    </>
  );
  const groupSx = {
    gridArea: "1 / 1",
    justifySelf: "center",
    display: "inline-flex",
    alignItems: "center",
    gap: 0.5,
  };
  const button = (
    <Button
      variant={contained ? "contained" : "outlined"}
      size="small"
      onClick={copy}
      disableRipple
      data-copied={copied || undefined}
      sx={(theme) => ({
        ...focusRing,
        ...(contained ? {} : outlinedAtRestOnTouch(theme)),
        ...(typeof sx === "function" ? sx(theme) : sx),
        ...(!contained && {
          '&[data-copied="true"], &[data-copied="true"]:hover, &[data-copied="true"]:active':
            {
              color: theme.palette.text.primary,
              backgroundColor: theme.palette.background.paper,
              borderColor: `${theme.palette.border.default} !important`,
            },
        }),
      })}
    >
      <Box
        component="span"
        sx={{ display: "inline-grid", justifyItems: "center" }}
      >
        <Box component="span" sx={groupSx}>
          {copied
            ? // The success token: 3:1 or more on the outlined button in both
              // schemes; on a filled one the check keeps the label's colour.
              group(
                "solar:check-circle-bold",
                COPIED_LABEL,
                contained ? undefined : "success.main",
              )
            : group("solar:copy-linear", label)}
        </Box>
        {[label, COPIED_LABEL].map((each) => (
          <Box
            key={each}
            component="span"
            aria-hidden="true"
            data-testid="label-sizer"
            sx={{ ...groupSx, visibility: "hidden" }}
          >
            {group("solar:copy-linear", each)}
          </Box>
        ))}
      </Box>
    </Button>
  );
  if (!preview) return button;
  const providesDetails = /^copy details\b/i.test(label);
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        gap: 1,
        minWidth: 0,
        maxWidth: "60ch",
      }}
    >
      <RequestPreview
        recipient={
          recipient || `${WORKSPACE_ADMIN} (${workspaceAdminWho(name)})`
        }
        text={previewText}
        label={providesDetails ? "Details preview" : "Request preview"}
      />
      {button}
    </Box>
  );
}

CopyRequest.propTypes = {
  /** The deployment gave a reason, so the request asks for a check. */
  hasReason: PropTypes.bool,
  /** Writes the request from the workspace's name, in place of the default. */
  request: PropTypes.func,
  /** The button's label. */
  label: PropTypes.string,
  /** The toast once copied. */
  toast: PropTypes.string,
  /** The view's primary button (filled), not the outlined secondary. */
  contained: PropTypes.bool,
  /** The role shown above the text when a preview is requested. */
  recipient: PropTypes.string,
  preview: PropTypes.bool,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.func]),
};

/**
 * One turn of the busy spinner. It turns the ring itself (the svg's circle),
 * not MUI's root: a turning root's box swings out past 16px at every angle
 * but a right one, while a turning circle leaves the root and its svg a
 * steady 16 x 16.
 */
const turn = keyframes`
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
`;

export function CheckIcon({ checking, idleIcon = "solar:restart-linear" }) {
  return (
    <Box
      component="span"
      sx={{
        width: 16,
        height: 16,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      {checking ? (
        // As big as the icon it stands in for, in the label's colour
        // (inherited). A steady dash (disableShrink) that is thick
        // enough to read at 16px: MUI's shrinking dash is a dot for part
        // of every turn. The circle turns, not the root, so the root
        // and its svg stay 16 x 16 (`turn`).
        <CircularProgress
          color="inherit"
          size={16}
          thickness={5}
          disableShrink
          data-testid="check-again-spinner"
          sx={{
            animation: "none",
            "& .MuiCircularProgress-circle": {
              transformBox: "fill-box",
              transformOrigin: "center",
              animation: `${turn} 1.4s linear infinite`,
            },
          }}
        />
      ) : (
        // A still arrow, unlike the busy spinner that replaces it.
        <Iconify icon={idleIcon} width={16} />
      )}
    </Box>
  );
}

CheckIcon.propTypes = {
  checking: PropTypes.bool,
  /** The still glyph shown while no check runs. */
  idleIcon: PropTypes.string,
};

/**
 * Read again after a fix. Still the same, `onChecked` runs, so the page can
 * say so. Busy, a 16px spinner takes the icon's own 16px slot and the label
 * reads "Checking…" in the same width, so nothing moves. The spinner is a
 * steady ring in the label's colour (it inherits it, as the still arrow
 * does), the same on the page, the banner and the drawer (all three use
 * this button).
 */
export function CheckAgain({
  onCheckAgain,
  onChecking,
  onChecked,
  onCheckFailed,
}) {
  const [checking, setChecking] = useState(false);
  const mounted = useRef(true);
  useEffect(() => {
    // StrictMode runs this effect twice: mark it mounted again after the first
    // cleanup, or a finished check would never leave its busy state.
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const check = async () => {
    setChecking(true);
    onChecking();
    let answered = false;
    let result;
    try {
      // A query's refetch resolves even when the read fails, with the error
      // beside the data it kept; only a read that came back counts as a check.
      result = await onCheckAgain();
      answered =
        (!result?.isError && !result?.error) || isSandboxesOff(result?.error);
    } catch (error) {
      // Still off as an error (an older EE's 503) is an answer too.
      result = { error };
      answered = isSandboxesOff(error);
    } finally {
      // Still mounted means this state still applies after the read.
      if (mounted.current) {
        setChecking(false);
        if (answered) onChecked(result);
        else onCheckFailed?.(result);
      }
    }
  };
  return (
    <Button
      variant="outlined"
      size="small"
      onClick={check}
      // Busy, it takes no second press, but keeps its look (below).
      disabled={checking}
      aria-busy={checking || undefined}
      disableRipple
      startIcon={<CheckIcon checking={checking} />}
      sx={(theme) => ({
        ...outlinedAtRest(theme),
        ...focusRing,
        // A mouse press leaves the pointer resting on the button while the
        // read runs, so the theme's grey hover fill would stay on after the
        // click. Hovered or pressed, it keeps its own fill; only its border
        // darkens under the pointer.
        "&:hover, &:active": {
          backgroundColor: theme.palette.background.paper,
          borderColor: `${theme.palette.border.strong} !important`,
        },
        ...outlinedAtRestOnTouch(theme),
        // Busy, it keeps its colours: "Checking…" is news, not a dead button.
        // The spinner inherits the label's colour from here too.
        "&.Mui-disabled": outlinedAtRest(theme),
      })}
    >
      <SteadyLabel
        label={checking ? CHECKING_LABEL : CHECK_LABEL}
        labels={[CHECK_LABEL, CHECKING_LABEL]}
      />
    </Button>
  );
}

CheckAgain.propTypes = {
  onCheckAgain: PropTypes.func.isRequired,
  onChecking: PropTypes.func.isRequired,
  onChecked: PropTypes.func.isRequired,
  onCheckFailed: PropTypes.func,
};

// RecoveryBundle renderers use the owner’s actions and attempt state. None of
// these controls starts reads, reclassifies answers, or builds a request.
const actionType = PropTypes.shape({
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  target: PropTypes.string,
});
const rowType = PropTypes.shape({
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
});
const requestType = PropTypes.shape({
  recipient: PropTypes.string,
  label: PropTypes.string,
  text: PropTypes.string,
  toast: PropTypes.string,
  diagnosticRows: PropTypes.arrayOf(rowType).isRequired,
  visibleStatus: rowType,
});
const checkType = PropTypes.shape({
  component: PropTypes.string.isRequired,
  outcome: PropTypes.string,
  lines: PropTypes.arrayOf(PropTypes.string).isRequired,
  secondary: actionType,
});
export const recoveryBundleType = PropTypes.shape({
  model: PropTypes.shape({
    cause: PropTypes.string,
    title: PropTypes.string,
    body: PropTypes.arrayOf(PropTypes.string).isRequired,
    primary: actionType,
    secondary: PropTypes.arrayOf(actionType).isRequired,
    request: requestType.isRequired,
    check: checkType.isRequired,
  }),
  fallback: PropTypes.bool.isRequired,
  checking: PropTypes.bool.isRequired,
  onCheck: PropTypes.func,
  onInteraction: PropTypes.func,
  surface: PropTypes.string.isRequired,
  scopeKey: PropTypes.string.isRequired,
});
export const recoveryHelpType = PropTypes.shape({
  operator: PropTypes.string,
  timing: PropTypes.string,
  host: PropTypes.string,
  member: PropTypes.string,
  updates: PropTypes.string,
  recipientDefinition: PropTypes.string,
});

const phoneTarget = {
  minHeight: { xs: 44, sm: 28 },
  whiteSpace: "normal",
  height: "auto",
};
const recoveryOutline = (theme) => ({
  ...outlinedAtRest(theme),
  borderColor: `${theme.palette.text.tertiary} !important`,
  "&:hover, &:active": {
    backgroundColor: theme.palette.background.paper,
    borderColor: `${theme.palette.text.tertiary} !important`,
  },
  ...outlinedAtRestOnTouch(theme, theme.palette.text.tertiary),
});
const recoveryFill = (theme) => {
  const { common, grey, mode } = theme.palette;
  const light = mode === "light";
  const backgroundColor = light ? grey[800] : common.white;
  const color = light ? common.white : grey[800];
  return {
    backgroundColor,
    color,
    "&:hover, &:active": { backgroundColor, color, boxShadow: "none" },
  };
};
const navigationSx = (theme, primary) => ({
  ...phoneTarget,
  ...focusRing,
  ...endIconGap,
  ...(primary ? recoveryFill(theme) : recoveryOutline(theme)),
});

function RecoveryCheck({ descriptor, checking, onCheck }) {
  // The model may publish "Checking…" as soon as the owner enters pending.
  // Size for both labels and anchor them at the cell start in either state.
  const label = checking ? CHECKING_LABEL : descriptor.label;
  return (
    <Button
      type="button"
      variant="outlined"
      size="small"
      onClick={() => {
        if (!checking) onCheck();
      }}
      aria-busy={checking || undefined}
      aria-disabled={checking || undefined}
      data-recovery-action="check-again"
      disableRipple
      startIcon={<CheckIcon checking={checking} />}
      sx={(theme) => ({
        ...phoneTarget,
        ...focusRing,
        ...recoveryOutline(theme),
        fontWeight: 500,
      })}
    >
      <SteadyLabel
        label={label}
        labels={[CHECK_LABEL, CHECKING_LABEL]}
        alignStart
      />
    </Button>
  );
}
RecoveryCheck.propTypes = {
  descriptor: actionType.isRequired,
  checking: PropTypes.bool.isRequired,
  onCheck: PropTypes.func.isRequired,
};

function RecoveryCopy({ descriptor, request, primary, scopeKey, help }) {
  const [feedback, setFeedback] = useState(null);
  const attempt = useRef(0);
  const timer = useRef(null);
  const fieldRef = useRef(null);
  const { label } = descriptor;
  const { text, recipient, toast } = request;
  const snapshotKey = JSON.stringify([scopeKey, label, recipient, text]);
  const current = feedback?.snapshotKey === snapshotKey ? feedback : null;
  const copied = current?.kind === "copied";
  const failed = current?.kind === "failed";
  const ui = recoveryCopy.copyUi;

  // Invalidate pending clipboard writes on draft/authority/scope changes (and
  // unmount). An old promise cannot announce, reset a timer, or steal focus.
  useLayoutEffect(() => {
    setFeedback(null);
    return () => {
      attempt.current += 1;
      clearTimeout(timer.current);
    };
  }, [snapshotKey]);
  useLayoutEffect(() => {
    if (failed && fieldRef.current) {
      fieldRef.current.focus();
      fieldRef.current.select();
    }
  }, [current, failed]);

  // Reserve the larger of the two complete icon-and-label groups, not the
  // label alone: the visible group stays centered in both states.
  const groupSx = {
    gridArea: "1 / 1",
    justifySelf: "center",
    display: "inline-flex",
    alignItems: "center",
    minWidth: 0,
    gap: 0.5,
  };
  const group = (isCopied, textLabel) => (
    <>
      <Iconify
        icon={isCopied ? "solar:check-circle-bold" : "solar:copy-linear"}
        width={16}
        aria-hidden="true"
        sx={{ flexShrink: 0, color: isCopied ? "success.main" : "inherit" }}
      />
      <span>{textLabel}</span>
    </>
  );
  const copy = async () => {
    const sequence = ++attempt.current;
    try {
      await navigator.clipboard.writeText(text);
      if (sequence !== attempt.current) return;
      clearTimeout(timer.current);
      setFeedback({ kind: "copied", snapshotKey });
      timer.current = setTimeout(() => setFeedback(null), 4000);
    } catch {
      if (sequence !== attempt.current) return;
      clearTimeout(timer.current);
      setFeedback({ kind: "failed", snapshotKey, text });
    }
  };
  return (
    <Box
      sx={{
        minWidth: 0,
        display: "grid",
        alignItems: "start",
        justifyItems: { xs: "stretch", sm: "center" },
      }}
    >
      <Button
        type="button"
        variant={primary && !copied ? "contained" : "outlined"}
        size="small"
        onClick={copy}
        data-copied={copied || undefined}
        data-recovery-action={descriptor.id}
        disableRipple
        sx={(theme) => ({
          ...phoneTarget,
          ...focusRing,
          border: "1px solid transparent",
          ...(primary && !copied
            ? recoveryFill(theme)
            : recoveryOutline(theme)),
        })}
      >
        <Box component="span" sx={{ display: "inline-grid", minWidth: 0 }}>
          <Box component="span" sx={groupSx}>
            {group(copied, copied ? ui.copied : label)}
          </Box>
          {[label, ui.copied].map((each) => (
            <Box
              key={each}
              component="span"
              aria-hidden="true"
              data-testid="label-sizer"
              sx={{ ...groupSx, visibility: "hidden" }}
            >
              {group(each === ui.copied, each)}
            </Box>
          ))}
        </Box>
      </Button>
      <Box
        aria-live="polite"
        aria-atomic="true"
        sx={{ width: 1, minWidth: 0, contain: "inline-size" }}
      >
        {copied && (
          <Typography
            variant="s2"
            color="text.secondary"
            component="p"
            sx={{ mt: 0.5 }}
          >
            {toast}
          </Typography>
        )}
        {failed && (
          <Typography
            variant="s2"
            color="text.primary"
            component="p"
            sx={{ mt: 0.5 }}
          >
            {ui.failed}
          </Typography>
        )}
      </Box>
      {failed && (
        <Box
          component="textarea"
          ref={fieldRef}
          aria-label={ui.fallbackLabel}
          readOnly
          value={current.text}
          rows={5}
          sx={{
            mt: 0.5,
            width: 1,
            boxSizing: "border-box",
            resize: "vertical",
            font: "inherit",
            padding: 1,
            bgcolor: "background.paper",
            color: "text.primary",
            border: "1px solid",
            borderColor: "text.tertiary",
            borderRadius: 1,
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        />
      )}
      {help && (
        <Typography
          component="p"
          variant="s2"
          color="text.secondary"
          sx={{
            mt: 0.5,
            maxWidth: { xs: "72ch", sm: "32ch" },
            textAlign: "left",
            overflowWrap: "anywhere",
          }}
        >
          {help}
        </Typography>
      )}
    </Box>
  );
}
RecoveryCopy.propTypes = {
  descriptor: actionType.isRequired,
  request: requestType.isRequired,
  primary: PropTypes.bool.isRequired,
  scopeKey: PropTypes.string.isRequired,
  help: PropTypes.string,
};

export function RecoveryPreview({ request }) {
  const [expanded, setExpanded] = useState(false);
  const region = React.useId();
  const rows = request.visibleStatus
    ? request.diagnosticRows.filter(
        ({ label }) => label !== request.visibleStatus.label,
      )
    : request.diagnosticRows;
  return (
    <Box sx={{ minWidth: 0, width: 1, maxWidth: "72ch" }}>
      <Button
        type="button"
        size="small"
        variant="text"
        onClick={() => setExpanded((open) => !open)}
        aria-expanded={expanded}
        aria-controls={region}
        disableRipple
        endIcon={
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={16}
          />
        }
        sx={{
          ...phoneTarget,
          ...focusRing,
          ...endIconGap,
          width: { xs: 1, sm: "auto" },
        }}
      >
        {recoveryCopy.copyUi.disclosure}
      </Button>
      <Box id={region} hidden={!expanded} sx={{ mt: 0.5, textAlign: "left" }}>
        {expanded &&
          (rows.length ? (
            <>
              <Typography
                component="p"
                variant="s3"
                color="text.secondary"
                sx={{ mb: 0.5 }}
              >
                For: {request.recipient}
              </Typography>
              <OffDiagnostic rows={rows} />
            </>
          ) : (
            <RequestPreview recipient={request.recipient} text={request.text} />
          ))}
      </Box>
    </Box>
  );
}
RecoveryPreview.propTypes = { request: requestType.isRequired };

const returnKey = "sandboxes.recovery.sign-in-focus";
const focusIntentTtl = 5 * 60 * 1000;
let updatesIntent = null;
const currentRoute = () => {
  const { pathname, search, hash } = window.location;
  return `${pathname}${search}${hash}`;
};
const focusAction = (root, id) =>
  root?.querySelector(`[data-recovery-action="${id}"]`);
const restoreFocus = (root, action) => {
  const target =
    focusAction(root, action) ||
    focusAction(root, "check-again") ||
    root?.querySelector("[data-recovery-heading]");
  target?.focus();
};

/**
 * Record where focus returns when the viewer comes back from the host's
 * sign-in (`"sign-in"`) or the Updates page (`"open-updates"`), for the
 * redesigned recovery screen's own actions. Returns the sign-in `returnTo`.
 */
export function rememberRecoveryReturn(action, workspaceId) {
  const route = currentRoute();
  if (action === "open-updates") {
    if (workspaceId)
      updatesIntent = {
        route,
        workspace: workspaceId,
        until: Date.now() + focusIntentTtl,
      };
    return route;
  }
  const returnTo = /^\/(?![/\\])/u.test(route) ? route : paths.dashboard.root;
  try {
    if (workspaceId && returnTo === route)
      sessionStorage.setItem(
        returnKey,
        JSON.stringify({
          route,
          workspace: workspaceId,
          until: Date.now() + focusIntentTtl,
        }),
      );
  } catch {
    // Sign-in must work even without storage.
  }
  return returnTo;
}

// Call only once the current workspace and its fresh owning answer are known.
// `allowed` is false for a denied/fallback scope, which consumes the intent.
export function useRecoveryFocusReturn(rootRef, allowed, settled = true) {
  const { currentWorkspaceId } = useWorkspace() || {};
  useEffect(() => {
    const root = rootRef?.current;
    if (!settled || !root || !currentWorkspaceId) return;
    const route = currentRoute();
    try {
      const intent = JSON.parse(sessionStorage.getItem(returnKey));
      if (intent) {
        sessionStorage.removeItem(returnKey);
        if (
          allowed &&
          intent.until > Date.now() &&
          intent.route === route &&
          intent.workspace === currentWorkspaceId
        ) {
          restoreFocus(root, "check-again");
          return;
        }
      }
    } catch {
      // The tab may disable session storage. Sign-in still works.
    }
    if (
      updatesIntent &&
      (updatesIntent.route === route || updatesIntent.until <= Date.now())
    ) {
      const intent = updatesIntent;
      updatesIntent = null;
      if (
        allowed &&
        intent.until > Date.now() &&
        intent.route === route &&
        intent.workspace === currentWorkspaceId
      ) {
        restoreFocus(root, "open-updates");
      }
    }
  }, [allowed, currentWorkspaceId, rootRef, settled]);
}

function RecoverySignIn({ descriptor }) {
  const { authenticated, logout } = useSafeAuthContext();
  const { currentWorkspaceId } = useWorkspace() || {};
  const signingIn = useRef(false);
  const signIn = async () => {
    if (signingIn.current) return;
    signingIn.current = true;
    const route = currentRoute();
    const returnTo = /^\/(?![/\\])/u.test(route) ? route : paths.dashboard.root;
    try {
      if (currentWorkspaceId && returnTo === route) {
        sessionStorage.setItem(
          returnKey,
          JSON.stringify({
            route,
            workspace: currentWorkspaceId,
            until: Date.now() + focusIntentTtl,
          }),
        );
      }
    } catch {
      // Sign-in must work even without storage.
    }
    try {
      if (authenticated) await logout?.();
    } catch {
      // The host clears local credentials before its remote logout request.
    }
    window.location.assign(
      `${paths.auth.jwt.login}?${new URLSearchParams({ returnTo })}`,
    );
  };
  return (
    <Button
      type="button"
      variant="outlined"
      size="small"
      disableRipple
      onClick={signIn}
      sx={(theme) => navigationSx(theme, false)}
    >
      {descriptor.label}
    </Button>
  );
}
RecoverySignIn.propTypes = { descriptor: actionType.isRequired };

// Preserve the exact strings while keeping the date and time indivisible.
export function RecoveryTimestamp({ text }) {
  const match = /\b\d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}:\d{2} UTC\b/u.exec(
    text,
  );
  if (!match) return text;
  return (
    <>
      {text.slice(0, match.index)}
      <Box
        component="span"
        sx={{ whiteSpace: "nowrap", color: "text.secondary" }}
      >
        {match[0]}
      </Box>
      {text.slice(match.index + match[0].length)}
    </>
  );
}
RecoveryTimestamp.propTypes = { text: PropTypes.string.isRequired };

export function RecoveryCheckResult({
  recovery,
  initialChecked,
  testId = "sandbox-check-result",
}) {
  const check = recovery.model?.check;
  if (recovery.fallback || !check) return null;
  const lines = recovery.checking
    ? []
    : check.lines.length
      ? check.lines
      : initialChecked
        ? [initialChecked]
        : [];
  const completed = !recovery.checking && check.lines.length > 0;
  return (
    <Box
      role="status"
      aria-label={recoveryCopy.checkLabel(check.component)}
      aria-live="polite"
      aria-atomic="true"
      data-testid={completed ? testId : undefined}
      sx={{
        width: "fit-content",
        maxWidth: { xs: 1, sm: "72ch" },
        minWidth: 0,
        minHeight: recovery.model.cause === "READY" ? undefined : { sm: 36 },
        textAlign: "left",
      }}
    >
      {lines.length > 0 && (
        <Box sx={{ display: "flex", alignItems: "flex-start", gap: 0.75 }}>
          {completed && (
            <Iconify
              icon={
                check.outcome === "ready"
                  ? "solar:check-circle-linear"
                  : "solar:info-circle-linear"
              }
              width={16}
              aria-hidden="true"
              sx={{ color: "text.primary", flexShrink: 0, mt: "1px" }}
            />
          )}
          <Box sx={{ minWidth: 0 }}>
            {lines.map((line, index) => (
              <Typography
                key={index}
                component="p"
                variant="s2"
                fontWeight={completed && index === 0 ? 500 : undefined}
                color={index === 0 ? "text.primary" : "text.secondary"}
              >
                <RecoveryTimestamp text={line} />
              </Typography>
            ))}
          </Box>
        </Box>
      )}
      {completed && check.secondary?.id === "sign-in" && (
        <RecoverySignIn descriptor={check.secondary} />
      )}
    </Box>
  );
}
RecoveryCheckResult.propTypes = {
  recovery: recoveryBundleType.isRequired,
  initialChecked: PropTypes.string,
  testId: PropTypes.string,
};

export function RecoveryActions({ recovery, help, onGuideOpen }) {
  const inRouter = useInRouterContext();
  const { currentWorkspaceId } = useWorkspace() || {};
  const { model, fallback, checking, onCheck, onInteraction, scopeKey } =
    recovery;
  const descriptors = fallback
    ? onCheck
      ? [{ id: "check-again", label: CHECK_LABEL }]
      : []
    : [model?.primary, ...(model?.secondary ?? [])].filter(Boolean);
  const render = (descriptor) => {
    const { id, label, target } = descriptor;
    const primary = descriptor === model?.primary;
    if (id === "check-again")
      return onCheck ? (
        <RecoveryCheck
          key={id}
          descriptor={descriptor}
          checking={checking}
          onCheck={onCheck}
        />
      ) : null;
    if (id === "copy-request" || id === "copy-details") {
      return (
        <RecoveryCopy
          key="copy"
          descriptor={descriptor}
          request={model.request}
          primary={primary}
          scopeKey={scopeKey}
          help={help?.member ?? help?.recipientDefinition}
        />
      );
    }
    const guide = id === "open-setup-guide";
    const updates = id === "open-updates";
    const settings = id === "open-settings";
    if (!(guide || updates || settings)) return null;
    const href = guide
      ? SELF_HOST_DOCS
      : updates
        ? paths.dashboard.settings.updates
        : sandboxSettingsHref(target);
    return (
      <Button
        key={id}
        component={!guide && inRouter ? RouterLink : "a"}
        href={href}
        {...(guide && {
          target: "_blank",
          rel: "noopener noreferrer",
          endIcon: <Iconify icon="solar:arrow-right-up-linear" width={16} />,
        })}
        onClick={(event) => {
          if (guide) {
            onGuideOpen?.();
            onInteraction?.("openedSetup");
          } else if (
            updates &&
            currentWorkspaceId &&
            !event.ctrlKey &&
            !event.metaKey &&
            !event.shiftKey &&
            !event.altKey
          ) {
            updatesIntent = {
              route: currentRoute(),
              workspace: currentWorkspaceId,
              until: Date.now() + focusIntentTtl,
            };
          }
        }}
        variant={primary ? "contained" : "outlined"}
        size="small"
        data-recovery-action={id}
        disableRipple
        sx={(theme) => ({
          ...navigationSx(theme, primary),
          ...(guide && { whiteSpace: "nowrap" }),
        })}
      >
        {label}
      </Button>
    );
  };
  if (!descriptors.length) return null;
  return (
    <Box
      data-testid="sandbox-off-actions"
      sx={{
        display: { xs: "grid", sm: "flex" },
        gridTemplateColumns: "minmax(0, 1fr)",
        minWidth: 0,
        width: { xs: 1, sm: "auto" },
        alignItems: "start",
        flexWrap: "wrap",
        justifyContent: "center",
        gap: 1,
      }}
    >
      {descriptors.map(render)}
    </Box>
  );
}
RecoveryActions.propTypes = {
  recovery: recoveryBundleType.isRequired,
  help: recoveryHelpType,
  onGuideOpen: PropTypes.func,
};
