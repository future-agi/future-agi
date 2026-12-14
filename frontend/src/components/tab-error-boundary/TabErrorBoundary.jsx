import React from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button } from "@mui/material";
import { ErrorBoundary } from "react-error-boundary";
import { LoadingScreen } from "src/components/loading-screen";
import { logger } from "src/utils/logger";
import { isChunkError } from "src/utils/lazyWithRetry";

// Contains a tab's render errors to the tab, so one bad cell cannot blank the
// page, and shows a loader while the tab's lazy chunk arrives. Shared by the
// Observe project page and the Insights hub.

const TabContentLoader = () => (
  <LoadingScreen
    variant="orbit"
    sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
  />
);

const TAB_ERROR_MESSAGE = "Could not load this tab";

const TabContentError = ({ error, resetErrorBoundary }) => {
  // Chunk load errors bubble to the app-level boundary's silent reload.
  if (isChunkError(error)) throw error;

  // A full reload actually changes state, unlike resetErrorBoundary() alone.
  const handleRetry = () => {
    resetErrorBoundary();
    window.location.reload();
  };

  return (
    <Box sx={{ p: 2, backgroundColor: "background.paper" }}>
      <Alert
        severity="error"
        action={
          <Button color="inherit" size="small" onClick={handleRetry}>
            Retry
          </Button>
        }
      >
        {TAB_ERROR_MESSAGE}
      </Alert>
    </Box>
  );
};

TabContentError.propTypes = {
  error: PropTypes.instanceOf(Error),
  resetErrorBoundary: PropTypes.func.isRequired,
};

export default function TabErrorBoundary({
  children,
  resetKey,
  logMessage = "Observe tab render failed",
}) {
  return (
    <ErrorBoundary
      FallbackComponent={TabContentError}
      resetKeys={[resetKey]}
      onError={(error) => logger.error(logMessage, error)}
    >
      <React.Suspense fallback={<TabContentLoader />}>
        {children}
      </React.Suspense>
    </ErrorBoundary>
  );
}

TabErrorBoundary.propTypes = {
  children: PropTypes.node.isRequired,
  resetKey: PropTypes.string,
  logMessage: PropTypes.string,
};
