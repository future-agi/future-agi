import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography, Button } from "@mui/material";
import { alpha } from "@mui/material/styles";

const TRUNCATE_LIMIT = 200;

export default function NodeErrorAlert({
  errorMessage,
  isSkipped = false,
  title,
}) {
  const [expanded, setExpanded] = useState(false);

  if (!errorMessage) {
    return null;
  }

  const isLong =
    errorMessage.length > TRUNCATE_LIMIT || errorMessage.includes("\n");
  const firstLine = errorMessage.split("\n")[0];
  const displayMessage =
    isLong && !expanded
      ? `${firstLine.slice(0, TRUNCATE_LIMIT)}${firstLine.length > TRUNCATE_LIMIT || errorMessage.includes("\n") ? "..." : ""}`
      : errorMessage;

  const tone = isSkipped ? "warning" : "error";
  const heading =
    title ?? (isSkipped ? "Node skipped" : "Node execution failed");

  return (
    <Box
      role="alert"
      data-testid="node-error-alert"
      sx={{
        mb: 1.5,
        p: 1.5,
        borderRadius: 1,
        border: (theme) => `1px solid ${alpha(theme.palette[tone].main, 0.35)}`,
        bgcolor: (theme) => alpha(theme.palette[tone].main, 0.08),
      }}
    >
      <Typography
        variant="subtitle2"
        sx={{
          color: (theme) => theme.palette[tone].dark,
          fontWeight: 600,
          mb: 0.5,
        }}
      >
        {heading}
      </Typography>
      <Typography
        variant="body2"
        sx={{
          color: (theme) => theme.palette.text.primary,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          fontFamily: "monospace",
          fontSize: "0.8125rem",
        }}
      >
        {displayMessage}
      </Typography>
      {isLong && (
        <Button
          size="small"
          color={tone}
          onClick={() => setExpanded((prev) => !prev)}
          sx={{ mt: 0.5, px: 0, minWidth: 0 }}
        >
          {expanded ? "Show less" : "Show full error"}
        </Button>
      )}
    </Box>
  );
}

NodeErrorAlert.propTypes = {
  errorMessage: PropTypes.string,
  isSkipped: PropTypes.bool,
  title: PropTypes.string,
};
