import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import CircularProgress from "@mui/material/CircularProgress";

import { dsRadius } from "src/theme/ds-tokens";

import EmbedGateIcon from "./EmbedGateIcon";
import { gateCopy } from "./gate-copy";
import { EMBED_STATUS } from "./use-embed-session";

// The calm panel shown over the frame while it is not usable: connecting,
// checking a key with the child, a gate the child reported (needs a key,
// refused), or no hello in time.
//
// A surface may name its own next step through `copy`:
// - `copy.action(status)` returns { label, onClick, disabled, testId } to replace the
//   default button (Reconnect, or Try again after no hello) for that state,
//   and adds the button under the spinner while waiting. Studio uses it when a
//   reconnect cannot bring a key back, so the button goes where one can be
//   pasted. Without it (the Console), the panel is unchanged. Its `secondary`,
//   of the same shape, is a second button beside it once nothing is awaited.
// - `copy.waitingNote` is one sentence under the spinner, e.g. that this
//   attempt has no key and will ask for the link.
// - `copy.slow` ({ note, retry }) is the sentence and the retry button under the
//   spinner once the wait has become long (`slow`).

const ICON = {
  [EMBED_STATUS.needsKey]: "key",
  [EMBED_STATUS.refused]: "shield",
  [EMBED_STATUS.timeout]: "unlinked",
};

function waitingText(status, label, copy) {
  if (status === EMBED_STATUS.diagnosing)
    return `Still connecting to ${label}. Checking what's wrong…`;
  if (status === EMBED_STATUS.checking)
    return copy?.checking || `Checking the key with ${label}…`;
  return copy?.connecting || `Connecting to ${label}…`;
}

export default function EmbedGateOverlay({
  status,
  diagnosis,
  slow = false,
  label,
  copy,
  openHref,
  onRetry,
}) {
  if (status === EMBED_STATUS.connected) return null;
  const waiting =
    status === EMBED_STATUS.connecting ||
    status === EMBED_STATUS.checking ||
    status === EMBED_STATUS.diagnosing;
  const text = gateCopy(status, { label, diagnosis, copy });
  const slowCopy = waiting && slow ? copy?.slow : null;
  const action =
    copy?.action?.(status) ||
    (slowCopy ? { label: slowCopy.retry, onClick: onRetry } : null);
  const waitingNote = waiting ? slowCopy?.note || copy?.waitingNote : null;

  const openDirectly = () => {
    if (openHref) window.open(openHref, "_blank", "noopener,noreferrer");
  };

  const spinner = (
    <Box
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 1.5,
        px: 2.25,
        py: 1.25,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <CircularProgress size={16} thickness={5} />
      <Typography variant="s1" color="text.secondary">
        {waitingText(status, label, copy)}
      </Typography>
    </Box>
  );

  // W21-CON-013: Align reconnect/gate CTA with the monochrome DS inverse token
  // in both Light (#18181B / #FFFFFF) and Dark (#FAFAFA / #0A0A0B) modes — no purple override.
  const gateActionSx = (theme) => ({
    bgcolor: "background.inverse",
    color: "background.paper",
    "&:hover": {
      bgcolor:
        theme.palette.mode === "light"
          ? theme.palette.grey[800]
          : theme.palette.grey[200],
    },
  });

  const actionButton = action ? (
    <Button
      variant="contained"
      color="inherit"
      size="small"
      sx={gateActionSx}
      disabled={action.disabled}
      onClick={action.onClick}
      data-testid={action.testId}
    >
      {action.label}
    </Button>
  ) : null;

  return (
    <Box
      role="status"
      aria-live="polite"
      data-testid="omega-embed-gate"
      data-state={status}
      data-cause={diagnosis?.cause || undefined}
      sx={{
        position: "absolute",
        inset: 0,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        px: 2,
        bgcolor: "background.default",
      }}
    >
      {waiting && !waitingNote && !actionButton ? spinner : null}
      {waiting && (waitingNote || actionButton) ? (
        <Stack
          spacing={1.5}
          alignItems="center"
          sx={{ maxWidth: 440, textAlign: "center" }}
        >
          {spinner}
          {waitingNote ? (
            <Typography
              variant="s1"
              color="text.secondary"
              data-testid="omega-embed-gate-note"
            >
              {waitingNote}
            </Typography>
          ) : null}
          {actionButton}
        </Stack>
      ) : null}
      {waiting ? null : (
        <Stack
          spacing={2}
          alignItems="center"
          sx={{ maxWidth: 440, textAlign: "center" }}
        >
          <Box
            sx={{
              width: 40,
              height: 40,
              borderRadius: `${dsRadius.md}px`,
              display: "grid",
              placeItems: "center",
              color: "text.secondary",
              bgcolor: "background.muted",
            }}
          >
            <EmbedGateIcon
              name={ICON[status] || ICON[EMBED_STATUS.timeout]}
              sx={{ fontSize: 18 }}
            />
          </Box>
          <Stack spacing={0.75}>
            <Typography
              variant="m3"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
            >
              {text?.title}
            </Typography>
            <Typography variant="s1" color="text.secondary">
              {text?.body}
            </Typography>
          </Stack>
          <Stack
            direction="row"
            spacing={1}
            flexWrap="wrap"
            justifyContent="center"
            useFlexGap
          >
            {actionButton || (
              <Button
                variant="contained"
                color="inherit"
                size="small"
                sx={gateActionSx}
                onClick={onRetry}
              >
                {status === EMBED_STATUS.timeout ? "Try again" : "Reconnect"}
              </Button>
            )}
            {action?.secondary ? (
              <Button
                variant="outlined"
                size="small"
                color="inherit"
                disabled={action.secondary.disabled}
                onClick={action.secondary.onClick}
                data-testid={action.secondary.testId}
              >
                {action.secondary.label}
              </Button>
            ) : null}
            {openHref ? (
              <Button
                variant="outlined"
                size="small"
                color="inherit"
                onClick={openDirectly}
                endIcon={
                  <EmbedGateIcon name="external" sx={{ fontSize: 14 }} />
                }
              >
                {`Open ${label} directly`}
              </Button>
            ) : null}
          </Stack>
        </Stack>
      )}
    </Box>
  );
}

EmbedGateOverlay.propTypes = {
  status: PropTypes.oneOf(Object.values(EMBED_STATUS)).isRequired,
  diagnosis: PropTypes.shape({
    cause: PropTypes.string,
    origin: PropTypes.string,
  }),
  slow: PropTypes.bool,
  label: PropTypes.string.isRequired,
  copy: PropTypes.shape({
    connecting: PropTypes.string,
    checking: PropTypes.string,
    needsKey: PropTypes.shape({
      title: PropTypes.string,
      body: PropTypes.string,
    }),
    refused: PropTypes.shape({
      title: PropTypes.string,
      body: PropTypes.string,
    }),
    diagnosis: PropTypes.func,
    waitingNote: PropTypes.node,
    slow: PropTypes.shape({
      note: PropTypes.string.isRequired,
      retry: PropTypes.string.isRequired,
    }),
    action: PropTypes.func,
  }),
  openHref: PropTypes.string,
  onRetry: PropTypes.func.isRequired,
};
