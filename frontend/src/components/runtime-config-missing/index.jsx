import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { releaseBootSplash } from "src/components/loading-screen";

/**
 * /config.js did not load, so the app does not know which server to call.
 * Say so and offer a reload, instead of a blank page whose requests go to
 * the viewer's own computer (config-global.js apiHostFor).
 */
export default function RuntimeConfigMissing({ onRetry }) {
  // index.html's #boot-splash covers #root until something releases it; the
  // app never mounts here, so this screen does.
  useEffect(() => {
    releaseBootSplash();
  }, []);
  return (
    <Box
      role="alert"
      sx={{
        minHeight: "100vh",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 2,
        px: 3,
        textAlign: "center",
      }}
    >
      <Typography variant="h6" component="h1">
        The app&apos;s settings did not load
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ maxWidth: 480 }}>
        The page could not load its settings file (/config.js), so it does not
        know which server to use. Retry in a moment. If this keeps happening,
        ask your administrator to check that the app serves /config.js.
      </Typography>
      <Button
        variant="contained"
        onClick={() => (onRetry ? onRetry() : window.location.reload())}
      >
        Retry
      </Button>
    </Box>
  );
}

RuntimeConfigMissing.propTypes = {
  onRetry: PropTypes.func,
};
