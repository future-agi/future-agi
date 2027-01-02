import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Popover from "@mui/material/Popover";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { visuallyHidden } from "@mui/utils";

import { GATEWAY_MONO } from "../../utils/fonts";

function ManualReference({ value, onHide, sx }) {
  const input = useRef(null);
  const descriptionId = useId();

  useEffect(() => {
    input.current?.focus();
    input.current?.select();
  }, []);

  return (
    <Box
      sx={{ display: "grid", gap: 0.5, minWidth: 0, ...sx }}
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        onHide();
      }}
    >
      <Typography
        id={descriptionId}
        role="alert"
        typography="s2"
        color="error.icon"
      >
        Couldn&apos;t copy. Select the reference below and copy it.
      </Typography>
      <TextField
        value={value}
        inputRef={input}
        inputProps={{
          "aria-label": "Reference",
          "aria-describedby": descriptionId,
          readOnly: true,
        }}
        size="small"
        fullWidth
        multiline
        minRows={1}
        maxRows={3}
        sx={{
          "& .MuiInputBase-root": {
            fontFamily: GATEWAY_MONO,
            minHeight: { xs: 44, sm: 32 },
          },
        }}
      />
      <Button
        variant="outlined"
        size="small"
        onClick={onHide}
        sx={{ justifySelf: "start", px: 0 }}
      >
        Hide reference
      </Button>
    </Box>
  );
}

ManualReference.propTypes = {
  value: PropTypes.string.isRequired,
  onHide: PropTypes.func.isRequired,
  sx: PropTypes.object,
};

export default function CopyReferenceWithFallback({
  value,
  renderTrigger,
  feedbackDuration = 1500,
  floating = false,
  fallbackSx,
}) {
  const latestAttempt = useRef(0);
  const [feedback, setFeedback] = useState(null);
  const copied = feedback?.copied === true;
  const failed = feedback?.copied === false;

  useEffect(() => {
    if (!feedback?.copied) return undefined;
    const timer = setTimeout(() => setFeedback(null), feedbackDuration);
    return () => clearTimeout(timer);
  }, [feedback, feedbackDuration]);

  const copy = async (event) => {
    event.stopPropagation();
    const anchor = event.currentTarget;
    const attempt = ++latestAttempt.current;
    let didCopy = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
        didCopy = true;
      }
    } catch {
      // The browser may block the write even when the API is present.
    }
    if (attempt === latestAttempt.current) {
      setFeedback({ attempt, copied: didCopy, anchor });
    }
  };

  const hideFallback = () => {
    latestAttempt.current += 1;
    // The popover restores focus to its trigger when it closes.
    if (!floating) feedback.anchor.focus();
    setFeedback(null);
  };

  const fallback = failed && (
    <ManualReference
      key={feedback.attempt}
      value={value}
      onHide={hideFallback}
      sx={fallbackSx}
    />
  );

  return (
    <>
      {renderTrigger({ copy, copied, failed })}
      <Box
        component="span"
        role="status"
        aria-live="polite"
        sx={visuallyHidden}
      >
        {copied ? "Copied" : ""}
      </Box>
      {failed &&
        (floating ? (
          // Fixed-height grid cells would clip the manual copy controls.
          <Popover
            open
            anchorEl={feedback.anchor}
            onClose={hideFallback}
            onClick={(event) => event.stopPropagation()}
            anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
            transformOrigin={{ vertical: "top", horizontal: "right" }}
            slotProps={{
              paper: {
                role: "dialog",
                "aria-label": "Copy reference",
                "aria-modal": true,
                sx: { width: 260, maxWidth: "calc(100vw - 32px)", p: 1.5 },
              },
            }}
          >
            {fallback}
          </Popover>
        ) : (
          fallback
        ))}
    </>
  );
}

CopyReferenceWithFallback.propTypes = {
  value: PropTypes.string.isRequired,
  renderTrigger: PropTypes.func.isRequired,
  feedbackDuration: PropTypes.number,
  floating: PropTypes.bool,
  fallbackSx: PropTypes.object,
};
