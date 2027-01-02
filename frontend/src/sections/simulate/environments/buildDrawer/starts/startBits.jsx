import PropTypes from "prop-types";
import { replayBlockProps } from "src/utils/replay-block";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { copyToClipboard } from "src/utils/utils";
import { useAuthContext } from "src/auth/hooks";
import CopyField from "../../components/CopyField";
import DisabledReason from "../../components/DisabledReason";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import { DISABLED_FALLBACK } from "../../panels/preflightCopy";
import { MONO } from "../forms/formBits";
import {
  BTN_SX,
  PANEL_SX,
  T12,
  T13,
  T14,
  chipSx,
  focusRing,
} from "../drawerStyles";

/*
  The pieces the starts share that the connect forms don't have, at the
  drawer's sizes.
*/

/** A quiet outlined tag: a world's agent type, "Any agent". */
export function QuietTag({ children }) {
  return (
    <Box
      component="span"
      sx={{
        ...T12,
        fontWeight: 500,
        color: "text.secondary",
        px: 0.75,
        height: 20,
        display: "inline-flex",
        alignItems: "center",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        flexShrink: 0,
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}
QuietTag.propTypes = { children: PropTypes.node };

export function SectionHead({ title, subtitle, action }) {
  return (
    <Stack
      direction="row"
      alignItems="flex-end"
      justifyContent="space-between"
      spacing={1.5}
      sx={{ mb: 1.75 }}
    >
      <Box minWidth={0}>
        <Typography component="h2" sx={{ ...T14, fontWeight: 600 }}>
          {title}
        </Typography>
        {subtitle && (
          <Typography sx={{ ...T13, color: "text.secondary", mt: 0.25 }}>
            {subtitle}
          </Typography>
        )}
      </Box>
      {action && <Box sx={{ flexShrink: 0 }}>{action}</Box>}
    </Stack>
  );
}
SectionHead.propTypes = {
  title: PropTypes.node,
  subtitle: PropTypes.node,
  action: PropTypes.node,
};

/** A bordered card with a titled head, as the design's SectionCard at drawer sizes. */
export function StartCard({ title, subtitle, action, children, sx }) {
  return (
    <Box sx={{ ...PANEL_SX, overflow: "hidden", ...sx }}>
      {(title || action) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={2}
          sx={{
            px: 2,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box minWidth={0}>
            <Typography component="div" sx={{ ...T13, fontWeight: 600 }}>
              {title}
            </Typography>
            {subtitle && (
              <Typography
                component="div"
                sx={{ ...T12, color: "text.secondary" }}
              >
                {subtitle}
              </Typography>
            )}
          </Box>
          {action}
        </Stack>
      )}
      {children}
    </Box>
  );
}
StartCard.propTypes = {
  title: PropTypes.node,
  subtitle: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
};

/**
 * The start's own bottom row: why it can't go yet, then its action. It
 * sticks to the drawer's bottom edge. A Viewer's action stays off and says
 * so, as in the other setup forms.
 */
export function StartFooter({
  hint: ownHint,
  alwaysShowHint = false,
  disabled: ownDisabled,
  onClick,
  label = "Build environment",
  icon = "solar:magic-stick-3-linear",
  sticky = true,
  sx,
}) {
  const { role } = useAuthContext();
  const { canEdit } = useSimulationAccess();
  const cannotBuild = Boolean(role) && !canEdit;
  const disabled = ownDisabled || cannotBuild;
  const hint = cannotBuild ? WORKSPACE_COPY.viewer.create : ownHint;
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      spacing={2}
      sx={{
        px: 2.5,
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        ...(sticky && { position: "sticky", bottom: 0, zIndex: 2 }),
        ...sx,
      }}
    >
      {(disabled || alwaysShowHint) && hint ? (
        <Typography sx={{ ...T12, color: "text.secondary" }}>{hint}</Typography>
      ) : (
        <Box />
      )}
      <DisabledReason disabled={disabled} reason={hint || DISABLED_FALLBACK}>
        <Button
          size="medium"
          variant="contained"
          color="primary"
          disabled={disabled}
          onClick={onClick}
          startIcon={<Iconify icon={icon} width={13} />}
          endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={13} />}
          sx={BTN_SX}
        >
          {label}
        </Button>
      </DisabledReason>
    </Stack>
  );
}
StartFooter.propTypes = {
  hint: PropTypes.node,
  alwaysShowHint: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
  label: PropTypes.node,
  icon: PropTypes.string,
  sticky: PropTypes.bool,
  sx: PropTypes.object,
};

/** A pickable chip that can be inert with its own quiet tag. */
export function TagChip({ icon, label, tag, on, disabled, onClick }) {
  return (
    <ButtonBase
      aria-pressed={on}
      disabled={disabled}
      onClick={onClick}
      sx={{ ...chipSx(on), "&.Mui-focusVisible": focusRing }}
    >
      {icon && <Iconify icon={icon} width={13} />}
      <Box
        component="span"
        sx={{ color: disabled ? "text.disabled" : "inherit" }}
      >
        {label}
      </Box>
      {tag && <QuietTag>{tag}</QuietTag>}
    </ButtonBase>
  );
}
TagChip.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.node,
  tag: PropTypes.node,
  on: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func,
};

const COPIED_RESET_MS = 1500;

/** An icon button that copies `value`, then shows a tick for a moment. */
export function CopyButton({ value, label = "Copy code", placement, sx }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    const ok = await copyToClipboard(value);
    if (!ok) return;
    setCopied(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(false), COPIED_RESET_MS);
  };
  return (
    <CustomTooltip
      show
      title={copied ? "Copied" : "Copy"}
      arrow
      size="small"
      placement={placement}
    >
      <IconButton
        size="small"
        onClick={copy}
        aria-label={copied ? "Copied" : label}
        sx={sx}
      >
        <Iconify
          icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
          width={14}
        />
      </IconButton>
    </CustomTooltip>
  );
}
CopyButton.propTypes = {
  value: PropTypes.string.isRequired,
  label: PropTypes.string,
  // The tooltip's side; MUI's default (bottom) when unset.
  placement: PropTypes.string,
  sx: PropTypes.object,
};

/**
 * Code in a muted box with a copy button. `dense` is the RL drawer's compact size:
 * 11px code that never wraps (a long line scrolls inside the box), the button in its own
 * top-right gutter so no text runs under it. `loading` shows a bar over each line instead.
 */
export function CodeBlock({
  code,
  wrap = false,
  dense = false,
  loading = false,
}) {
  const lines = code.split("\n");
  return (
    <Box
      sx={{
        position: "relative",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        bgcolor: dense ? "background.neutral" : "action.hover",
        ...(dense && {
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          pl: 1.5,
          pr: 0.5,
          py: 0.5,
        }),
      }}
    >
      {!dense && (
        <CopyButton
          value={code}
          sx={{
            position: "absolute",
            top: 6,
            right: 6,
            visibility: loading ? "hidden" : "visible",
          }}
        />
      )}
      <Box
        component="pre"
        sx={{
          m: 0,
          fontFamily: MONO,
          color: "text.primary",
          overflowX: "auto",
          ...(dense
            ? {
                flex: 1,
                minWidth: 0,
                typography: "s2",
                whiteSpace: "pre",
                // With the box's 4px, 8px round the code, and the first line level
                // with the 24px copy button.
                py: 0.5,
              }
            : {
                p: 1.5,
                pr: 5,
                fontSize: 11,
                lineHeight: "16px",
                whiteSpace: wrap ? "pre-wrap" : "pre",
              }),
        }}
      >
        {loading
          ? lines.map((line, i) =>
              !line ? (
                <Box key={i} sx={{ height: "1lh" }} />
              ) : (
                <Skeleton
                  key={i}
                  variant="text"
                  sx={{
                    bgcolor: "divider",
                    width: "fit-content",
                    maxWidth: "100%",
                  }}
                >
                  <span>{line}</span>
                </Skeleton>
              ),
            )
          : code}
      </Box>
      {dense && (
        // hidden, not removed, so the box keeps its loaded width
        <CopyButton
          value={code}
          sx={{
            p: 0.5,
            flexShrink: 0,
            visibility: loading ? "hidden" : "visible",
          }}
        />
      )}
    </Box>
  );
}
CodeBlock.propTypes = {
  code: PropTypes.string.isRequired,
  wrap: PropTypes.bool,
  dense: PropTypes.bool,
  loading: PropTypes.bool,
};

/**
 * Numbered terminal steps: a title, a line on what it does and the command
 * to copy, joined by a rule.
 */
export function LocalSteps({ steps, dense = false, loading = false }) {
  return (
    <Stack spacing={0}>
      {steps.map((s, i) => (
        <Stack key={s.title} direction="row" spacing={1.75}>
          <Stack alignItems="center" sx={{ flexShrink: 0 }}>
            <Box
              sx={{
                width: 24,
                height: 24,
                borderRadius: "50%",
                display: "grid",
                placeItems: "center",
                border: "1px solid",
                borderColor: "divider",
                ...T12,
                fontWeight: 600,
                color: "text.secondary",
              }}
            >
              {i + 1}
            </Box>
            {i < steps.length - 1 && (
              <Box
                sx={{
                  flex: 1,
                  width: "1px",
                  bgcolor: "divider",
                  my: 0.75,
                  minHeight: 24,
                }}
              />
            )}
          </Stack>
          <Box
            sx={{ flex: 1, minWidth: 0, pb: i < steps.length - 1 ? 2.25 : 0 }}
          >
            <Typography
              sx={{
                ...(dense ? { typography: "s2" } : T13),
                fontWeight: "fontWeightSemiBold",
              }}
            >
              {s.title}
            </Typography>
            <Typography
              component="div"
              sx={{
                ...T12,
                color: dense ? "text.tertiary" : "text.secondary",
                mb: 1,
              }}
            >
              {s.body}
            </Typography>
            {s.extra}
            {s.cmd == null ? null : (
              <Box {...(s.blocked && replayBlockProps())}>
                {dense || s.cmd.includes("\n") ? (
                  <CodeBlock
                    code={s.cmd}
                    dense={dense}
                    loading={loading || Boolean(s.loading)}
                  />
                ) : (
                  <CopyField value={s.cmd} wrap />
                )}
              </Box>
            )}
            {s.hint && (
              <Typography sx={{ ...T12, color: "text.secondary", mt: 0.75 }}>
                {s.hint}
              </Typography>
            )}
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}
LocalSteps.propTypes = {
  // [{ title, body, hint?, cmd?, extra?, loading?, blocked? }]; `extra` sits above the command, a
  // step with no `cmd` has none, `loading` holds bars over that step's command alone, and
  // `blocked` keeps a command holding a secret out of session replay.
  steps: PropTypes.arrayOf(PropTypes.object).isRequired,
  // The RL drawer's compact size (11px titles and code); the build drawer keeps today's.
  dense: PropTypes.bool,
  // Bars over each command line until its values are known.
  loading: PropTypes.bool,
};
