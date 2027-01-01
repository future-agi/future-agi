import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import { alpha } from "@mui/material/styles";

import { copyText } from "../code/clipboard";
import StudioIcon from "./StudioIcon";

const MONO =
  'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace';

// One shell command in a quiet code block, with a copy button that confirms
// with a check for a moment. It wraps only between words, never inside a
// flag, and is built from inline elements so it can sit inside a sentence's
// paragraph.
export default function CopyableCommand({ command, testId }) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const timer = useRef(null);
  const textRef = useRef(null);
  const mountedRef = useRef(false);
  const attemptRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearTimeout(timer.current);
    };
  }, []);

  const selectText = () => {
    const node = textRef.current;
    const selection = window.getSelection?.();
    if (!node || !selection) return;
    const range = document.createRange();
    range.selectNodeContents(node);
    selection.removeAllRanges();
    selection.addRange(range);
  };

  const copy = async () => {
    const attempt = attemptRef.current + 1;
    attemptRef.current = attempt;
    clearTimeout(timer.current);
    timer.current = null;
    if (mountedRef.current) {
      setCopied(false);
      setCopyFailed(false);
    }

    let didCopy = false;
    try {
      didCopy = await copyText(command, textRef.current?.parentElement);
    } catch {
      didCopy = false;
    }

    if (!mountedRef.current || attemptRef.current !== attempt) return;

    if (!didCopy) {
      // No clipboard permission or fallback support: select the text so
      // Cmd/Ctrl+C works and explain how to finish the copy manually.
      selectText();
      setCopyFailed(true);
      return;
    }

    setCopied(true);
    timer.current = setTimeout(() => {
      if (mountedRef.current) {
        setCopied(false);
        timer.current = null;
      }
    }, 1800);
  };

  return (
    <Box
      component="span"
      data-testid={testId}
      sx={{
        display: "flex",
        alignItems: "center",
        flexWrap: "wrap",
        gap: 1,
        pl: 1.5,
        pr: 0.5,
        py: 0.5,
        minWidth: 0,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: (theme) =>
          theme.palette.mode === "light"
            ? alpha(theme.palette.grey[500], 0.06)
            : alpha(theme.palette.common.white, 0.04),
      }}
    >
      <Box
        component="span"
        aria-hidden
        sx={{ fontFamily: MONO, fontSize: 12, color: "text.disabled" }}
      >
        $
      </Box>
      <Box
        component="code"
        ref={textRef}
        data-testid={testId ? `${testId}-text` : undefined}
        sx={{
          flex: 1,
          minWidth: 0,
          fontFamily: MONO,
          fontSize: 12,
          lineHeight: "18px",
          color: "text.primary",
          whiteSpace: "normal",
          py: 0.5,
        }}
      >
        {command.split(" ").map((word, index) => (
          <React.Fragment key={`${word}-${index}`}>
            {index > 0 ? " " : null}
            <Box component="span" sx={{ whiteSpace: "nowrap" }}>
              {word}
            </Box>
          </React.Fragment>
        ))}
      </Box>
      <Tooltip title={copied ? "Copied" : "Copy command"}>
        <IconButton
          size="small"
          onClick={copy}
          aria-label="Copy command"
          data-testid={testId ? `${testId}-copy` : undefined}
          sx={{ color: copied ? "success.main" : "text.secondary" }}
        >
          <StudioIcon name={copied ? "check" : "copy"} size={16} />
        </IconButton>
      </Tooltip>
      {copyFailed ? (
        <Box
          component="span"
          aria-live="polite"
          aria-atomic="true"
          data-testid={testId ? `${testId}-failure` : undefined}
          sx={{
            flexBasis: "100%",
            color: "error.main",
            typography: "s2",
          }}
        >
          Copy failed. Press Cmd/Ctrl+C to copy manually.
        </Box>
      ) : null}
    </Box>
  );
}

CopyableCommand.propTypes = {
  command: PropTypes.string.isRequired,
  testId: PropTypes.string,
};
