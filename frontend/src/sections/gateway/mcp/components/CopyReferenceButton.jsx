import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";

// An identifier is never content on a gateway page (1122 A6): it sits behind
// this action, which copies it for a support request or a log search.
export default function CopyReferenceButton({
  value,
  label = "Copy reference",
  ...rest
}) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async (event) => {
    event.stopPropagation();
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };
  return (
    <Button
      size="small"
      variant="outlined"
      color="inherit"
      onClick={copy}
      aria-label={label}
      {...rest}
    >
      {copied ? "Copied" : label}
    </Button>
  );
}

CopyReferenceButton.propTypes = {
  value: PropTypes.string.isRequired,
  label: PropTypes.string,
};
