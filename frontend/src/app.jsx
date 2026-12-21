import React, { Suspense, useEffect } from "react";
import { useLocation } from "react-router-dom";
import {
  clearChunkReloadAttempt,
  isChunkError,
  requestChunkReload,
} from "src/utils/lazyWithRetry";

// ----------------------------------------------------------------------

import Router from "src/routes/sections";
import DefaultDocumentTitle from "src/layouts/dashboard/DefaultDocumentTitle";

import ThemeProvider from "src/theme";

import { useScrollToTop } from "src/hooks/use-scroll-to-top";

import { releaseBootSplash } from "src/components/loading-screen";
import { MotionLazy } from "src/components/animate/motion-lazy";
import { SettingsProvider } from "src/components/settings/context";

import { AuthProvider } from "src/auth/context/jwt";
import { WorkspaceProvider } from "src/contexts/WorkspaceContext";
import { OrganizationProvider } from "src/contexts/OrganizationContext";
import { SnackbarProvider } from "./components/snackbar";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { queryDevtoolsVisible } from "./utils/queryDevtools";
import { deploymentInfoQueryOptions } from "./hooks/useDeploymentMode";
import { ErrorBoundary } from "react-error-boundary";
import ErrorFallback from "./pages/ErrorFallback";
import { WebSocketProvider } from "./components/websocket/use-socket";
import { registerGlobalCleanup } from "./utils/memory-management";
import * as Sentry from "@sentry/react";
import logger from "./utils/logger";
import { useGoogleReCaptcha } from "react-google-recaptcha-v3";
import { setRecaptchaExecutor } from "./utils/recaptchaService";
import { AudioPlaybackProvider } from "./components/custom-audio/context-provider/AudioPlaybackContext";
import { handleError } from "./utils/queryErrorHandler";

const SettingsDrawer = React.lazy(
  () => import("src/components/settings/drawer"),
);
const UploadLimitNotification = React.lazy(
  () => import("./components/rate-limit-modal/RateLimitModal"),
);
const ReactQueryDevtools = React.lazy(() =>
  import("@tanstack/react-query-devtools").then((m) => ({
    default: m.ReactQueryDevtools,
  })),
);

// ----------------------------------------------------------------------
export function shouldRetryQuery(failureCount, error) {
  // The axios interceptor flattens rejections to { ...errData, statusCode }
  // with no `.response`, so read the flattened statusCode (falling back to
  // response.status for any error that bypassed the interceptor).
  const status = error?.statusCode ?? error?.response?.status;
  if (status && status >= 400 && status < 500) return false;
  return failureCount < 2;
}

const queryClient = new QueryClient({
  queryCache: new QueryCache({
    onError: handleError,
  }),
  mutationCache: new MutationCache({
    onError: handleError,
  }),
  defaultOptions: {
    queries: {
      // Data is fresh for 5s; after that remount/focus/reconnect refetch —
      // the cached value is shown instantly, then updated in place
      staleTime: 5 * 1000,
      // Keep unused data in cache for 1 min
      gcTime: 1 * 60 * 1000,
      // Refetch when the tab regains focus, on remount, and on reconnect
      refetchOnWindowFocus: true,
      refetchOnMount: true,
      refetchOnReconnect: true,
      // Retry network/timeout/5xx failures (survives an intermittently
      // stalling backend) but not 4xx, which won't change on retry.
      retry: shouldRetryQuery,
      retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 8000),
    },
  },
});

// Start fetching deployment-info immediately at boot so auth routes do not
// wait for React mount before beginning the request.
if (typeof window !== "undefined") {
  queryClient.prefetchQuery(deploymentInfoQueryOptions()).catch(() => {});
}

// R3 G0: the React Query Devtools palm-tree bubble sat over content on every
// screen. It renders only with `?rqdevtools=1` (remembered for the tab;
// `?rqdevtools=0` turns it off).
function useRqDevtoolsFlag(search) {
  const param = new URLSearchParams(search).get("rqdevtools");
  try {
    if (param === "1") window.sessionStorage.setItem("fa.rqdevtools", "1");
    if (param === "0") window.sessionStorage.removeItem("fa.rqdevtools");
    return window.sessionStorage.getItem("fa.rqdevtools") === "1";
  } catch {
    return param === "1";
  }
}

// the capability contract: a prototype build labels every page. The env check is static,
// so a build without prototype mode emits no label chunk and no label text.
const PrototypeLabel =
  import.meta.env.VITE_ENVIRONMENT === "local" &&
  import.meta.env.VITE_PROTOTYPE_MODE === "true"
    ? React.lazy(() => import("src/components/prototype-label/PrototypeLabel"))
    : null;

// The TanStack Query devtools button: development builds only, never with the embedded Omega console.
const SHOW_QUERY_DEVTOOLS = queryDevtoolsVisible(import.meta.env);

export default function App() {
  useScrollToTop();
  const location = useLocation();
  const showRqDevtools = useRqDevtoolsFlag(location.search);

  // Register global memory cleanup
  useEffect(() => {
    return registerGlobalCleanup();
  }, []);

  // First commit: drop the index.html boot splash unless a SplashScreen
  // (auth or deployment check) took it over.
  useEffect(() => {
    releaseBootSplash();
  }, []);

  const logError = (error, info) => {
    // Chunk errors after a deploy — silently reload once instead of showing error page
    if (isChunkError(error) && requestChunkReload(error)) return;

    Sentry.captureException(error, {
      contexts: {
        react: {
          componentStack: info.componentStack,
        },
      },
    });
    logger.error("Error:", error);
  };

  // setting up recaptcha
  const { executeRecaptcha } = useGoogleReCaptcha();

  useEffect(() => {
    if (executeRecaptcha) {
      setRecaptchaExecutor(executeRecaptcha);
    }
  }, [executeRecaptcha]);

  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <OrganizationProvider>
          <WorkspaceProvider>
            <WebSocketProvider>
              <SettingsProvider
                defaultSettings={{
                  themeMode: "system", // 'light' | 'dark' | 'system'
                  themeDirection: "ltr", //  'rtl' | 'ltr'
                  themeContrast: "default", // 'default' | 'bold'
                  themeLayout: "vertical", // 'vertical' | 'horizontal' | 'mini'
                  themeColorPresets: "purple", // 'default' | 'cyan' | 'purple' | 'blue' | 'orange' | 'red'
                  themeStretch: false,
                }}
              >
                <ThemeProvider>
                  {PrototypeLabel && (
                    <Suspense fallback={null}>
                      <PrototypeLabel />
                    </Suspense>
                  )}
                  <MotionLazy>
                    <SnackbarProvider>
                      <AudioPlaybackProvider>
                        <Suspense fallback={null}>
                          <SettingsDrawer />
                        </Suspense>
                        <ErrorBoundary
                          FallbackComponent={({
                            error,
                            resetErrorBoundary,
                          }) => {
                            return (
                              <ErrorFallback
                                error={error}
                                resetErrorBoundary={() => {
                                  resetErrorBoundary();
                                  clearChunkReloadAttempt();
                                  window.location.reload();
                                }}
                              />
                            );
                          }}
                          onError={logError}
                        >
                          <DefaultDocumentTitle />
                          <Router />
                          <Suspense fallback={null}>
                            <UploadLimitNotification />
                          </Suspense>
                        </ErrorBoundary>
                      </AudioPlaybackProvider>
                    </SnackbarProvider>
                  </MotionLazy>
                </ThemeProvider>
              </SettingsProvider>
            </WebSocketProvider>
          </WorkspaceProvider>
        </OrganizationProvider>
      </AuthProvider>
      {SHOW_QUERY_DEVTOOLS && showRqDevtools && (
        <Suspense fallback={null}>
          <ReactQueryDevtools initialIsOpen={false} />
        </Suspense>
      )}
    </QueryClientProvider>
  );
}
