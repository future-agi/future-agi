import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";

import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { copyText } from "src/sections/omega/code/clipboard";

// Copies `text`; the icon turns into a check for two seconds.
export default function CopyButton({ text, label = "Copy", onCopied }) {
  const [copied, setCopied] = useState(false);
  const resetTimerRef = useRef(null);
  const mountedRef = useRef(true);
  const operationRef = useRef(0);
  const buttonRef = useRef(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      operationRef.current += 1;
      if (resetTimerRef.current !== null) {
        clearTimeout(resetTimerRef.current);
        resetTimerRef.current = null;
      }
    };
  }, []);

  const copy = async () => {
    const operation = operationRef.current + 1;
    operationRef.current = operation;

    if (resetTimerRef.current !== null) {
      clearTimeout(resetTimerRef.current);
      resetTimerRef.current = null;
    }
    setCopied(false);

    let didCopy = false;
    try {
      const copyContainer = buttonRef.current?.closest?.(
        '[role="dialog"], .MuiDrawer-paper, .MuiModal-root',
      );
      didCopy = await copyText(text, copyContainer);
    } catch {
      didCopy = false;
    }

    if (!mountedRef.current || operationRef.current !== operation) {
      return;
    }

    if (didCopy === true) {
      setCopied(true);
      if (resetTimerRef.current !== null) {
        clearTimeout(resetTimerRef.current);
      }
      resetTimerRef.current = setTimeout(() => {
        resetTimerRef.current = null;
        if (mountedRef.current && operationRef.current === operation) {
          setCopied(false);
        }
      }, 2000);
      try {
        onCopied?.();
      } catch {
        // Keep the copied feedback reset even when the callback throws.
      }
      return;
    }

    setCopied(false);
    enqueueSnackbar("Couldn't copy. Copy it manually.", { variant: "error" });
  };

  return (
    <Tooltip title={copied ? "Copied" : label}>
      <IconButton
        ref={buttonRef}
        size="small"
        aria-label={label}
        onClick={copy}
      >
        <Iconify
          icon={copied ? "solar:check-circle-linear" : "solar:copy-linear"}
          width={14}
        />
      </IconButton>
    </Tooltip>
  );
}

CopyButton.propTypes = {
  text: PropTypes.string.isRequired,
  label: PropTypes.string,
  onCopied: PropTypes.func,
};
