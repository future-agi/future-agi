import React from "react";
import PropTypes from "prop-types";

import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import {
  useCopyCode,
  visuallyHidden,
} from "src/components/empty-state/useCopyCode";
import { vetRefusal } from "src/utils/refusal";
import { statusColors } from "src/utils/runStatus";

// A refusal is FA declining on purpose (a policy, setup, trust, limit, auth or
// input check), not a failure: a neutral card, never the danger colours. It
// shows the cause, the next step (an action when the screen offers one, else
// copyable text) and the code, small. Cause and next are React text only, so
// markup in them shows literally, and only their vetted form is shown: a
// field that fails the showable checks (src/utils/refusal.js vetRefusal)
// reads as the code's fixed sentence. Every line wraps at the view width. It is a
// named region, not an alert; the copy result is read out by its own status
// node so the whole card is not read again.

const WRAP = {
  overflowWrap: "anywhere",
  wordBreak: "break-word",
  whiteSpace: "normal",
  minWidth: 0,
};

export default function RefusalCard({ refusal, onAction, actionLabel, sx }) {
  const { codeRef, copy, tooltip, status } = useCopyCode();
  if (!refusal) return null;
  const { cause, next, code } = vetRefusal(refusal);

  return (
    <Box
      role="region"
      aria-label="Request refused"
      sx={[
        (theme) => {
          const neutral = statusColors(theme, "neutral");
          return {
            display: "flex",
            gap: 1,
            alignItems: "flex-start",
            minWidth: 0,
            maxWidth: "100%",
            boxSizing: "border-box",
            p: 1.5,
            border: "1px solid",
            borderColor: neutral.border,
            borderRadius: 1,
            backgroundColor: neutral.bg,
            color: "text.primary",
          };
        },
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      <Box
        sx={(theme) => ({
          display: "flex",
          flexShrink: 0,
          pt: "1px",
          color: statusColors(theme, "neutral").fg,
        })}
        aria-hidden="true"
      >
        <Iconify icon="solar:info-circle-linear" width={16} />
      </Box>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 0.5,
          flex: 1,
          minWidth: 0,
        }}
      >
        <Typography variant="s1" component="p" sx={{ ...WRAP, m: 0 }}>
          {cause}
        </Typography>
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: 1,
            minWidth: 0,
          }}
        >
          <Typography
            ref={codeRef}
            variant="s1"
            component="p"
            color="text.secondary"
            sx={{ ...WRAP, m: 0, flex: "1 1 12rem" }}
          >
            {next}
          </Typography>
          {onAction ? (
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={onAction}
              sx={{ flexShrink: 0, maxWidth: "100%", ...WRAP }}
            >
              {actionLabel || "Continue"}
            </Button>
          ) : (
            <Tooltip title={tooltip}>
              <IconButton
                size="small"
                aria-label="Copy next step"
                onClick={() => copy(next)}
                sx={{ flexShrink: 0 }}
              >
                <Iconify icon="solar:copy-linear" width={16} />
              </IconButton>
            </Tooltip>
          )}
        </Box>
        <Typography
          variant="s3"
          component="p"
          color="text.tertiary"
          sx={{ ...WRAP, m: 0, fontFamily: "monospace" }}
        >
          {code}
        </Typography>
        {!onAction && (
          <Box component="span" role="status" sx={visuallyHidden}>
            {status}
          </Box>
        )}
      </Box>
    </Box>
  );
}

RefusalCard.propTypes = {
  refusal: PropTypes.shape({
    kind: PropTypes.string,
    code: PropTypes.string.isRequired,
    cause: PropTypes.string.isRequired,
    next: PropTypes.string.isRequired,
    docs: PropTypes.string,
    retryable: PropTypes.bool,
  }),
  onAction: PropTypes.func,
  actionLabel: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array, PropTypes.func]),
};
