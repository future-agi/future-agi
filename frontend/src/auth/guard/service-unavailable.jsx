import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import {
  SERVICE_UNAVAILABLE_TITLE,
  serviceUnavailableText,
} from "../startup-wait";

/**
 * The whole page while the start-up read waits after a 5xx or network outage.
 * Keeps the session intact, retries automatically with bounded backoff, and
 * lets the user trigger an immediate retry.
 */
export default function ServiceUnavailable({
  waitMs,
  retrying = false,
  onRetry,
}) {
  return (
    <Box
      role="status"
      aria-live="polite"
      sx={{
        minHeight: "100vh",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 1,
        px: 3,
        textAlign: "center",
        bgcolor: "background.default",
      }}
    >
      <Typography
        component="h1"
        typography="m2"
        fontWeight="fontWeightSemiBold"
        color="text.primary"
      >
        {SERVICE_UNAVAILABLE_TITLE}
      </Typography>
      <Typography
        typography="s1"
        color="text.secondary"
        sx={{ maxWidth: 440, textWrap: "balance" }}
      >
        {serviceUnavailableText(waitMs, retrying)}
      </Typography>
      {onRetry && (
        <Button
          type="button"
          variant="outlined"
          size="small"
          disabled={retrying}
          onClick={onRetry}
          sx={{ mt: 1 }}
        >
          {retrying ? "Retrying…" : "Retry now"}
        </Button>
      )}
    </Box>
  );
}

ServiceUnavailable.propTypes = {
  waitMs: PropTypes.number.isRequired,
  retrying: PropTypes.bool,
  onRetry: PropTypes.func,
};
