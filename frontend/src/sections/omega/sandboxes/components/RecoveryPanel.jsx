import React, {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";

import { recoveryCopy } from "../lib/recovery";
import { CheckIcon, focusRing, outlinedAtRestOnTouch } from "./OffActions";

const COPIED_MS = 4000;
// Every action runs without MUI's ripple (its press and focus ripples paint
// over the button); keyboard focus shows the design system's outline. Icons
// keep a 6px gap on the label's side, the start icon's and the end icon's alike.
const ACTION_SX = {
  minHeight: { xs: 44, sm: 36 },
  width: { xs: 1, sm: "auto" },
  whiteSpace: "nowrap",
  // Doubled class: MUI's own medium-size icon margin (8px) is as specific as
  // a plain descendant rule and is inserted later. Pixels, not spacing units:
  // the theme's spacing scale rounds 0.75 up.
  "&& .MuiButton-startIcon": { marginRight: "6px" },
  "&& .MuiButton-endIcon": { marginLeft: "6px", marginRight: 0 },
  ...focusRing,
};

// "27 Nov 2026, 14:32:15 UTC": the date and time stay one unit (K7).
const STAMP = /(\d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}:\d{2} UTC)/;

/** A resolver line with its timestamp kept on one line. */
function Stamped({ text }) {
  if (typeof text !== "string") return text ?? null;
  return String(text)
    .split(STAMP)
    .map((part, index) =>
      index % 2 === 1 ? (
        <Box component="span" key={index} sx={{ whiteSpace: "nowrap" }}>
          {part}
        </Box>
      ) : (
        part
      ),
    );
}

Stamped.propTypes = { text: PropTypes.node };

const actionShape = PropTypes.shape({
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  target: PropTypes.string,
});

/**
 * Copy for the resolver's request: the same control turns into "Copied" for
 * four seconds, with one polite line under it. On rejection the exact text
 * appears in a read-only field, focused and selected for a native copy.
 */
function CopyAction({ action, request, primary, memberHelp = null }) {
  // `attempt` makes a repeated rejection refocus the field and re-announce.
  const [{ state, attempt, snapshot }, setCopy] = useState({
    state: null,
    attempt: 0,
    snapshot: "",
  });
  const timer = useRef(null);
  const field = useRef(null);
  // The latest write's token: a write that lands after a newer write, or
  // after the request it copied was replaced, never speaks.
  const latest = useRef(0);
  const text = request.text ?? "";
  // A poll that only moves the request's time keeps the confirmation; any
  // other change to what would be copied (recipient, action, workspace,
  // cause or facts) clears it.
  const material = [
    action.id,
    request.recipient,
    request.label,
    ...text.split("\n").filter((line) => !line.startsWith("Checked at:")),
  ].join("|");
  useEffect(
    () => () => {
      latest.current += 1;
      clearTimeout(timer.current);
    },
    [],
  );
  useEffect(() => {
    latest.current += 1;
    setCopy((prev) => ({ ...prev, state: null }));
    clearTimeout(timer.current);
  }, [material]);
  useEffect(() => {
    if (state === "failed" && field.current) {
      field.current.focus();
      field.current.select();
    }
  }, [state, attempt]);
  const copy = async () => {
    clearTimeout(timer.current);
    latest.current += 1;
    const token = latest.current;
    const exact = text;
    try {
      await navigator.clipboard.writeText(exact);
      if (token !== latest.current) return;
      setCopy((prev) => ({
        state: "copied",
        attempt: prev.attempt + 1,
        snapshot: exact,
      }));
      timer.current = setTimeout(
        () => setCopy((prev) => ({ ...prev, state: null })),
        COPIED_MS,
      );
    } catch {
      if (token !== latest.current) return;
      setCopy((prev) => ({
        state: "failed",
        attempt: prev.attempt + 1,
        snapshot: exact,
      }));
    }
  };
  const copied = state === "copied";
  return (
    <Box sx={{ display: "grid", gap: 0.5, width: { xs: 1, sm: "auto" } }}>
      <Button
        variant={primary && !copied ? "contained" : "outlined"}
        color={primary && !copied ? "primary" : "inherit"}
        size="medium"
        onClick={copy}
        disableRipple
        data-testid={`recovery-action-${action.id}`}
        data-recovery-action={action.id}
        startIcon={
          <Box
            component="span"
            sx={{ display: "inline-flex", width: 16, height: 16 }}
          >
            <Iconify
              icon={copied ? "solar:check-circle-linear" : "solar:copy-linear"}
              width={16}
            />
          </Box>
        }
        sx={ACTION_SX}
      >
        <Box component="span" sx={{ display: "grid" }}>
          <Box
            component="span"
            sx={{
              gridArea: "1 / 1",
              textAlign: "start",
              visibility: copied ? "hidden" : "visible",
            }}
          >
            {action.label}
          </Box>
          <Box
            component="span"
            aria-hidden={!copied}
            sx={{
              gridArea: "1 / 1",
              textAlign: "start",
              visibility: copied ? "visible" : "hidden",
            }}
          >
            {recoveryCopy.copyUi.copied}
          </Box>
        </Box>
      </Button>
      <Typography
        component="p"
        typography="s3"
        color="text.secondary"
        aria-live="polite"
        data-testid="recovery-copy-status"
        sx={{ minHeight: "1em", m: 0 }}
      >
        {copied ? (
          request.toast
        ) : state === "failed" ? (
          // Keyed by attempt so a repeated failure is announced again.
          <span key={attempt}>{recoveryCopy.copyUi.failed}</span>
        ) : (
          ""
        )}
      </Typography>
      {state === "failed" && (
        <Box component="label" sx={{ display: "grid", gap: 0.5 }}>
          <Typography component="span" typography="s3" color="text.secondary">
            {recoveryCopy.copyUi.fallbackLabel}
          </Typography>
          <Box
            component="textarea"
            ref={field}
            readOnly
            value={snapshot}
            rows={Math.min(8, snapshot.split("\n").length)}
            data-testid="recovery-request-text"
            sx={{ font: "inherit", fontSize: 13, p: 1, width: 1 }}
          />
        </Box>
      )}
      {memberHelp && (
        <Typography
          component="p"
          typography="s3"
          color="text.secondary"
          data-testid="recovery-member-help"
          sx={{ m: 0, maxWidth: "60ch", overflowWrap: "anywhere" }}
        >
          {memberHelp}
        </Typography>
      )}
    </Box>
  );
}

CopyAction.propTypes = {
  action: actionShape.isRequired,
  request: PropTypes.object.isRequired,
  primary: PropTypes.bool,
  /** The member's recipient-discovery cue, shown in the Copy cell. */
  memberHelp: PropTypes.string,
};

const CHECK_LABELS = ["Check again", "Checking…"];

function CheckAction({ action, checking, onCheckAgain }) {
  const current = action.label;
  const labels = CHECK_LABELS.includes(current)
    ? CHECK_LABELS
    : [current, ...CHECK_LABELS];
  return (
    <Button
      variant="outlined"
      color="inherit"
      size="medium"
      aria-busy={checking || undefined}
      aria-disabled={checking || undefined}
      onClick={() => {
        if (!checking) onCheckAgain();
      }}
      disableRipple
      data-testid="recovery-action-check-again"
      data-recovery-action="check-again"
      // The steady 16px ring of the other Check again buttons, in the label's
      // colour, in the same 16px slot as the still icon.
      startIcon={
        <CheckIcon checking={checking} idleIcon="solar:refresh-linear" />
      }
      sx={(theme) => ({
        ...ACTION_SX,
        backgroundColor: theme.palette.background.paper,
        "&& .MuiButton-startIcon": {
          ...ACTION_SX["&& .MuiButton-startIcon"],
          color: "inherit",
          "& .svg-color, & svg": { color: "inherit" },
        },
        // A mouse press leaves the pointer on the button while the read runs:
        // hovered or pressed it keeps its own fill, only its border darkens.
        "&:hover, &:active": {
          backgroundColor: theme.palette.background.paper,
          borderColor: `${theme.palette.border.strong} !important`,
        },
        // On touch, a tap leaves :hover stuck; keep the button at rest.
        ...outlinedAtRestOnTouch(theme),
      })}
    >
      {/* Both labels share one cell, so "Checking…" moves neither the icon
          nor the label; only the current one is visible and named. */}
      <Box component="span" sx={{ display: "inline-grid" }}>
        {labels.map((label) => (
          <Box
            key={label}
            component="span"
            data-label-cell=""
            aria-hidden={label !== current || undefined}
            style={{ visibility: label === current ? "visible" : "hidden" }}
            sx={{ gridArea: "1 / 1", textAlign: "start" }}
          >
            {label}
          </Box>
        ))}
      </Box>
    </Button>
  );
}

CheckAction.propTypes = {
  action: actionShape.isRequired,
  checking: PropTypes.bool,
  onCheckAgain: PropTypes.func.isRequired,
};

function LinkAction({ action, primary, onAction }) {
  const external = action.target === "setup-guide";
  return (
    <Button
      variant={primary ? "contained" : "outlined"}
      color={primary ? "primary" : "inherit"}
      size="medium"
      onClick={() => onAction(action)}
      disableRipple
      data-testid={`recovery-action-${action.id}`}
      data-recovery-action={action.id}
      endIcon={
        external ? (
          <Iconify icon="solar:arrow-right-up-linear" width={16} />
        ) : null
      }
      sx={(theme) =>
        primary
          ? ACTION_SX
          : {
              ...ACTION_SX,
              backgroundColor: theme.palette.background.paper,
              // Back from the guide's tab the pointer may rest on it: the
              // outlined action keeps its own fill, only its border darkens.
              "&:hover, &:active": {
                backgroundColor: theme.palette.background.paper,
                borderColor: `${theme.palette.border.strong} !important`,
              },
              ...outlinedAtRestOnTouch(theme),
            }
      }
    >
      {action.label}
    </Button>
  );
}

LinkAction.propTypes = {
  action: actionShape.isRequired,
  primary: PropTypes.bool,
  onAction: PropTypes.func.isRequired,
};

/** The fixed result slot under the actions. */
function CheckResult({ check, initial, onAction }) {
  const [first, second] = check.lines;
  const icon =
    check.outcome === "ready"
      ? "solar:check-circle-linear"
      : check.outcome === "failed"
        ? "solar:danger-triangle-linear"
        : "solar:info-circle-linear";
  return (
    <Box
      role="status"
      aria-live="polite"
      aria-label={recoveryCopy.checkLabel(check.component)}
      data-testid="recovery-check-result"
      data-outcome={check.outcome ?? ""}
      sx={{ minHeight: 40, display: "grid", gap: 0.25 }}
    >
      {first ? (
        <>
          <Typography
            component="p"
            typography="s2"
            color="text.primary"
            sx={{ m: 0, display: "flex", gap: 0.75, alignItems: "flex-start" }}
          >
            <Iconify icon={icon} width={16} sx={{ mt: "2px", flexShrink: 0 }} />
            <span>
              <Stamped text={first} />
            </span>
          </Typography>
          {second && (
            <Typography
              component="p"
              typography="s2"
              color="text.secondary"
              sx={{ m: 0, pl: 2.75 }}
            >
              {second}
            </Typography>
          )}
          {check.secondary && (
            <Box sx={{ pl: 2.75, pt: 0.5 }}>
              <Button
                variant="outlined"
                color="inherit"
                size="medium"
                onClick={() => onAction(check.secondary)}
                disableRipple
                data-testid={`recovery-result-${check.secondary.id}`}
                data-recovery-action={check.secondary.id}
                sx={ACTION_SX}
              >
                {check.secondary.label}
              </Button>
            </Box>
          )}
        </>
      ) : initial ? (
        <Typography
          component="p"
          typography="s3"
          color="text.secondary"
          sx={{ m: 0 }}
        >
          <Stamped text={initial} />
        </Typography>
      ) : null}
    </Box>
  );
}

CheckResult.propTypes = {
  check: PropTypes.object.isRequired,
  initial: PropTypes.string,
  onAction: PropTypes.func.isRequired,
};

/** "Show what will be copied", below the actions and the result slot. */
function Preview({ request }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  if (!request.text) return null;
  const rows = request.diagnosticRows.filter(
    (row) => row !== request.visibleStatus && row.label !== "Status",
  );
  return (
    <Box sx={{ display: "grid", gap: 1, justifyItems: "start" }}>
      <Button
        variant="text"
        color="inherit"
        size="medium"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen((value) => !value)}
        data-testid="recovery-preview-toggle"
        startIcon={
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={16}
          />
        }
      >
        {recoveryCopy.copyUi.disclosure}
      </Button>
      {open && (
        <Box
          id={id}
          data-testid="recovery-preview"
          sx={{
            width: 1,
            p: 1.5,
            borderRadius: 1,
            border: (theme) => `1px solid ${theme.palette.divider}`,
            display: "grid",
            gap: 0.75,
          }}
        >
          <Typography component="p" typography="s2" sx={{ m: 0 }}>
            For: {request.recipient}
          </Typography>
          {rows.length > 0 ? (
            <Box
              component="dl"
              sx={{
                m: 0,
                display: "grid",
                gridTemplateColumns: { xs: "1fr", sm: "max-content 1fr" },
                columnGap: 2,
                rowGap: 0.5,
              }}
            >
              {rows.map((row) => (
                <React.Fragment key={row.label}>
                  <Typography
                    component="dt"
                    typography="s3"
                    color="text.secondary"
                  >
                    {row.label}
                  </Typography>
                  <Typography
                    component="dd"
                    typography="s3"
                    sx={{ m: 0, overflowWrap: "break-word" }}
                  >
                    <Stamped text={row.value} />
                  </Typography>
                </React.Fragment>
              ))}
            </Box>
          ) : (
            <Typography
              component="pre"
              typography="s3"
              sx={{
                m: 0,
                whiteSpace: "pre-wrap",
                overflowWrap: "break-word",
                fontFamily: "inherit",
              }}
            >
              <Stamped text={request.text} />
            </Typography>
          )}
        </Box>
      )}
    </Box>
  );
}

Preview.propTypes = { request: PropTypes.object.isRequired };

/**
 * The redesigned Sandboxes off screen. Every word and action comes from the
 * resolver's model (`resolveRecovery`) and `recoveryCopy.actionHelp`; this
 * component only binds the actions and lays the model out.
 */
export default function RecoveryPanel({
  model,
  help,
  initialChecked = null,
  checking = false,
  onCheckAgain,
  onAction,
  testId = "sandboxes-recovery",
}) {
  const headingId = useId();
  const heading = useRef(null);
  const frame = useRef(null);
  const focusInside = useRef(false);
  const actions = [model.primary, ...model.secondary].filter(Boolean);
  // K4: when a new answer removes the focused control, focus the heading.
  const shape = `${model.cause}|${actions.map(({ id }) => id).join(",")}`;
  useLayoutEffect(() => {
    if (!focusInside.current) return;
    const active = document.activeElement;
    if (!active || active === document.body || !frame.current?.contains(active))
      heading.current?.focus();
  }, [shape]);
  const render = (action) => {
    const primary = action === model.primary;
    if (action.id === "copy-request" || action.id === "copy-details")
      return (
        <CopyAction
          key={action.id}
          action={action}
          request={model.request}
          primary={primary}
          memberHelp={help.member}
        />
      );
    if (action.id === "check-again")
      return (
        <CheckAction
          key={action.id}
          action={action}
          checking={checking}
          onCheckAgain={onCheckAgain}
        />
      );
    return (
      <LinkAction
        key={action.id}
        action={action}
        primary={primary}
        onAction={onAction}
      />
    );
  };
  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      data-testid={testId}
      data-cause={model.cause ?? ""}
      ref={frame}
      onFocus={() => {
        focusInside.current = true;
      }}
      onBlur={(event) => {
        focusInside.current = Boolean(
          event.relatedTarget && frame.current?.contains(event.relatedTarget),
        );
        // A control removed while focused blurs with no related target.
        if (!event.relatedTarget) focusInside.current = true;
      }}
      sx={{
        flex: 1,
        minWidth: 0,
        display: "flex",
        justifyContent: "center",
        pt: { xs: 2, sm: 6 },
        pb: { xs: 4, sm: 6 },
      }}
    >
      <Box
        sx={{
          width: 1,
          maxWidth: "72ch",
          display: "grid",
          gap: 2,
          alignContent: "start",
        }}
      >
        <Box
          aria-hidden="true"
          sx={{
            width: 48,
            height: 48,
            borderRadius: 1.5,
            display: "grid",
            placeItems: "center",
            bgcolor: "action.hover",
            color: "text.secondary",
          }}
        >
          <Iconify
            icon={
              model.cause === "HOST"
                ? "solar:box-linear"
                : "solar:info-circle-linear"
            }
            width={24}
          />
        </Box>
        <Typography
          id={headingId}
          ref={heading}
          data-recovery-heading="true"
          component="h2"
          variant="m1"
          fontWeight="fontWeightSemiBold"
          color="text.primary"
          tabIndex={-1}
          sx={{ m: 0, textWrap: "balance" }}
        >
          {model.title}
        </Typography>
        <Box sx={{ display: "grid", gap: 0.5 }}>
          {model.body.map((sentence) => (
            <Typography
              key={sentence}
              component="p"
              variant="s1"
              color="text.secondary"
              sx={{ m: 0, textWrap: "pretty", overflowWrap: "anywhere" }}
            >
              {sentence}
            </Typography>
          ))}
          {help.host && (
            <Typography
              component="p"
              variant="s3"
              color="text.secondary"
              sx={{ m: 0, mt: 0.5 }}
            >
              {help.host}
            </Typography>
          )}
        </Box>
        {model.request.visibleStatus && (
          <Typography
            component="p"
            typography="s2"
            color="text.primary"
            data-testid="recovery-visible-status"
            sx={{ m: 0 }}
          >
            {model.request.visibleStatus.label}:{" "}
            {model.request.visibleStatus.value}
          </Typography>
        )}
        {(help.operator || help.timing || help.updates) && (
          <Box sx={{ display: "grid", gap: 0.5 }}>
            {help.timing && (
              <Typography
                component="p"
                variant="s1"
                color="text.secondary"
                data-testid="recovery-timing"
                sx={{ m: 0 }}
              >
                {help.timing}
              </Typography>
            )}
            {help.operator && (
              <Typography
                component="p"
                typography="s2"
                color="text.secondary"
                sx={{ m: 0 }}
              >
                {help.operator}
              </Typography>
            )}
            {help.updates && (
              <Typography
                component="p"
                typography="s2"
                color="text.secondary"
                id={`${headingId}-updates`}
                sx={{ m: 0 }}
              >
                {help.updates}
              </Typography>
            )}
          </Box>
        )}
        <Box
          data-testid="recovery-actions"
          sx={{
            display: "flex",
            flexDirection: { xs: "column", sm: "row" },
            flexWrap: "wrap",
            alignItems: { xs: "stretch", sm: "flex-start" },
            gap: 1,
          }}
        >
          {actions.map(render)}
        </Box>
        <CheckResult
          check={model.check}
          initial={initialChecked}
          onAction={onAction}
        />
        <Preview request={model.request} />
      </Box>
    </Box>
  );
}

RecoveryPanel.propTypes = {
  /** A `resolveRecovery` model with a non-ready cause. */
  model: PropTypes.object.isRequired,
  /** `recoveryCopy.actionHelp(evidence, viewer, model)`. */
  help: PropTypes.object.isRequired,
  /** `recoveryCopy.initialChecked(evidence)`. */
  initialChecked: PropTypes.string,
  checking: PropTypes.bool,
  onCheckAgain: PropTypes.func.isRequired,
  /** Binds a navigation action (`open-setup-guide`, `open-updates`, `open-settings`, `sign-in`). */
  onAction: PropTypes.func.isRequired,
  testId: PropTypes.string,
};
