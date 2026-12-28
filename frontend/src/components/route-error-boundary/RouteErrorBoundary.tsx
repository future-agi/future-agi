import type { ErrorInfo, ReactNode } from "react";
import { ErrorBoundary, type FallbackProps } from "react-error-boundary";
import { useLocation } from "react-router-dom";
import ErrorState from "src/components/error-state";
import { isChunkError } from "src/utils/lazyWithRetry";
import { logger } from "src/utils/logger";

function RouteError({ error }: FallbackProps) {
  // The app-level boundary reloads once for a chunk a deploy replaced.
  if (isChunkError(error)) throw error;

  return (
    <ErrorState
      title="This page couldn't be displayed"
      detail="Something on it failed to load. Retry reloads the page."
      onRetry={() => window.location.reload()}
      sx={{ minHeight: 420 }}
    />
  );
}

const report = (error: unknown, info: ErrorInfo) => {
  if (isChunkError(error)) return;
  logger.error("Page render failed", error, {
    componentStack: info.componentStack,
  });
};

/** Keeps a page's render error on that page, with the app's menu still there. */
export default function RouteErrorBoundary({
  children,
}: {
  children: ReactNode;
}) {
  const { pathname } = useLocation();
  return (
    <ErrorBoundary
      FallbackComponent={RouteError}
      resetKeys={[pathname]}
      onError={report}
    >
      {children}
    </ErrorBoundary>
  );
}
