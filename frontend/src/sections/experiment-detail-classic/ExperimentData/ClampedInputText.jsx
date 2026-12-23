import React, { useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography } from "@mui/material";

const LINES = 3;

// Input text cut at three lines. "Show all" appears only when the text is
// actually cut off, measured in the browser, so it follows the drawer width,
// the script and the font rather than a character count.
export default function ClampedInputText({ text, open, onToggle }) {
  const ref = useRef(null);
  const [clamped, setClamped] = useState(false);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return undefined;
    const measure = () => setClamped(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text, open]);

  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        ref={ref}
        typography="s2"
        color={text ? "text.primary" : "text.disabled"}
        sx={{
          display: "-webkit-box",
          WebkitLineClamp: open ? "unset" : LINES,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
          wordBreak: "break-word",
        }}
      >
        {text || "—"}
      </Typography>
      {(clamped || open) && (
        <ButtonBase
          onClick={onToggle}
          aria-expanded={open}
          data-testid="experiment-row-input-more"
          sx={{
            mt: 0.25,
            typography: "s3",
            color: "primary.main",
            borderRadius: 0.5,
          }}
        >
          {open ? "Show less" : "Show all"}
        </ButtonBase>
      )}
    </Box>
  );
}

ClampedInputText.propTypes = {
  text: PropTypes.string,
  open: PropTypes.bool,
  onToggle: PropTypes.func,
};
