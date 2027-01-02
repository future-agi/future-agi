import React from "react";
import { Suspense } from "react";
import ReactDOM from "react-dom/client";
import {
  BrowserRouter,
  createRoutesFromChildren,
  matchRoutes,
  useLocation,
  useNavigationType,
} from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
// Before the router: it has to be the first to hear of Back.
import "./utils/popBeforeRouter";
import { importWithRecovery } from "./utils/chunkRecovery";
import { configureLocalMonaco } from "./utils/localMonaco";

configureLocalMonaco();

// Self-hosted WOFF2 faces (Inter + editor IBM Plex Sans).
import "./assets/fonts/fonts.css";

import "./components/charts/apex-defaults";
import App from "./app";
import { bootstrapSamlSession } from "./auth/saml-bootstrap";
import { captureAwsMarketplaceLinkCode } from "./auth/aws-marketplace-link";
import { SplashScreen } from "./components/loading-screen";
import {
  CURRENT_ENVIRONMENT,
  GOOGLE_SITE_KEY,
  HOST_API,
  RUNTIME_CONFIG_MISSING,
  SENTRY_DSN,
} from "./config-global";
import RuntimeConfigMissing from "./components/runtime-config-missing";
import * as Sentry from "@sentry/react";
import { guardSentryTransport } from "./sections/omega/embed/telemetry/sentry-replay-transport";
import {
  redactEmbedSecrets,
  scrubEmbedSecrets,
} from "./sections/omega/embed/telemetry/guard";
import {
  sentryBeforeBreadcrumb,
  sentryScrubEvent,
  sentryShouldTraceRequest,
} from "./sections/omega/embed/telemetry/sdk-guards";
import {
  noteSentryReplayPath,
  samlUrlPrivacyIntegration,
  scrubSamlBreadcrumb,
  scrubSamlSpan,
  scrubSamlTelemetryEvent,
} from "./utils/saml-telemetry-urls";
import {
  insightsUrlPrivacyIntegration,
  scrubInsightsBreadcrumb,
  scrubInsightsEvent,
  scrubInsightsSpan,
} from "./utils/insights-telemetry";
import { applyReplayRouteRule } from "./utils/sentry-replay-routes";
import {
  scrubBlockedUiBreadcrumb,
  withoutDocumentAddresses,
} from "./utils/replay-link-events";
import {
  resolveSentryRelease,
  scrubSentryUserPii,
} from "./utils/sentry-privacy";
import logger from "./utils/logger";
import { settleOmegaConsoleSwitch } from "./sections/omega/shell/flags";
import { GoogleReCaptchaProvider } from "react-google-recaptcha-v3";
import { initPostHog, syncPostHogReplay } from "./utils/PostHog";
// Google Ads, Reddit and X (Twitter) pixels are disabled. Google Analytics
// loads from VITE_GA_ID (googleAnalytics.js) and Google Tag Manager from
// VITE_GTM_ID (index.html). To restore a pixel, uncomment its import and call
// below.
// import { initGoogleAds } from "./utils/googleAds";
// import { initReddit } from "./utils/redditAds";
// import { initTwitter } from "./utils/twitterAds";
import { applyTranslationDomGuard } from "./utils/translationDomGuard";

applyTranslationDomGuard();

// Move an AWS Marketplace link code out of the address bar before Sentry,
// PostHog or the router read the URL.
captureAwsMarketplaceLinkCode();

const IS_PRODUCTION = CURRENT_ENVIRONMENT === "production";
const DEFAULT_TRACES_SAMPLE_RATE = IS_PRODUCTION ? 0.1 : 1.0;
const tracesSampleRateEnv = import.meta.env.VITE_SENTRY_TRACES_SAMPLE_RATE;
const configuredTracesSampleRate = Number(
  tracesSampleRateEnv === "" ? undefined : tracesSampleRateEnv,
);
const sentryTracesSampleRate = Number.isFinite(configuredTracesSampleRate)
  ? configuredTracesSampleRate
  : DEFAULT_TRACES_SAMPLE_RATE;

// Local-only: stream traces to the Spotlight viewer on :8969 instead of
// sentry.io. Start it with `npx @spotlightjs/spotlight`.
const SENTRY_SPOTLIGHT_ENABLED =
  import.meta.env.DEV && import.meta.env.VITE_SENTRY_SPOTLIGHT === "true";

// Browser/extension/network errors that are never actionable. Dropping them
// keeps the issue stream focused on real application bugs.
const SENTRY_IGNORE_ERRORS = [
  // Benign ResizeObserver loop notifications fired by many UI libraries
  "ResizeObserver loop limit exceeded",
  "ResizeObserver loop completed with undelivered notifications",
  // Stale chunk after a deploy - the app reloads to recover
  "Loading chunk",
  "Loading CSS chunk",
  "Failed to fetch dynamically imported module",
  "Importing a module script failed",
  // User connectivity / aborted navigations, not app faults
  "NetworkError when attempting to fetch resource",
  "Network request failed",
  "Failed to fetch",
  "TypeError: cancelled",
  "AbortError",
  "Non-Error promise rejection captured",
  // Transient third-party / backend load failures: surfaced to the user via
  // snackbars but not actionable as Sentry issues (adblock/HTTP for Stripe.js,
  // a backend 500 for pricing-card-details, transient CDN fetch on SW update).
  "Failed to load Stripe.js",
  "Failed to get pricing card details",
  "Failed to update a ServiceWorker",
  // SW update() rejects with these when the worker is redundant or the
  // registration is gone (FRONTEND-194 / FRONTEND-1BF). Not actionable.
  "newestWorker is null",
  "Cannot update a null/nonexistent service worker registration",
  // Background request hit a 401 with no refresh token: the refresh helper
  // throws this and the user is logged out as expected (FRONTEND-1D9 / 1D7).
  "No refresh token",
  // Vite dev-server only: when the dep-optimizer re-bundles .vite/deps and
  // forces a reload, a transformed chunk can transiently inject the same
  // top-level declaration twice, throwing e.g. "Identifier 'PROJECT_SOURCE'
  // has already been declared". These are caught by React's dev
  // invokeguardedcallback with no stacktrace, so the .vite/deps frame filter
  // in beforeSend below never matches them. A real prod build fails at build
  // time, so this message never originates from a shipped bundle.
  "has already been declared",
];

Sentry.init({
  dsn: SENTRY_DSN,
  transport: (options) =>
    guardSentryTransport(Sentry.makeFetchTransport(options)),
  // Do not attach IP/user PII automatically; user context is set explicitly
  // (and scrubbed) by the logger where it is actually needed.
  sendDefaultPii: false,
  environment: CURRENT_ENVIRONMENT || "development",
  release: resolveSentryRelease(),
  integrations: [
    // Router-aware tracing names page loads by route pattern
    // (/dashboard/observe/:id) instead of the raw URL, so each page
    // aggregates into one row in Sentry.
    Sentry.reactRouterV6BrowserTracingIntegration({
      useEffect: React.useEffect,
      useLocation,
      useNavigationType,
      createRoutesFromChildren,
      matchRoutes,
      enableInp: false,
      beforeStartSpan: (options) => ({
        ...options,
        name: redactEmbedSecrets(options.name),
      }),
      // Don't instrument third-party marketing/analytics beacons (Google Ads,
      // GTM, GA, Reddit/Twitter pixels) — their repeated conversion pings get
      // flagged as N+1 API-call perf issues even though they aren't app fetches.
      // Nor requests to a local Studio/Console server on loopback.
      shouldCreateSpanForRequest: (url) =>
        !/(?:googleadservices|googletagmanager|google-analytics|doubleclick|googlesyndication|redditstatic|reddit\.com|ads-twitter|t\.co|analytics\.twitter)\.com/i.test(
          url,
        ) && sentryShouldTraceRequest(url),
    }),
    samlUrlPrivacyIntegration(),
    insightsUrlPrivacyIntegration(),
    ...(SENTRY_SPOTLIGHT_ENABLED ? [Sentry.spotlightBrowserIntegration()] : []),
  ],
  // 100% tracing in production is expensive and noisy; sample at 10% there and
  // keep full fidelity in lower environments. Override via VITE_SENTRY_TRACES_SAMPLE_RATE.
  tracesSampleRate: sentryTracesSampleRate,
  replaysSessionSampleRate: 0.1,
  replaysOnErrorSampleRate: 1.0,
  enabled: CURRENT_ENVIRONMENT !== "local",
  ignoreErrors: SENTRY_IGNORE_ERRORS,
  // Ignore noise injected by browser extensions / third-party scripts.
  denyUrls: [/extensions\//i, /^chrome:\/\//i, /^moz-extension:\/\//i],
  tracePropagationTargets: [HOST_API],
  // Each hook runs the SAML projection first, then Insights, then the replay
  // and previewed-document scrubbers, then the embed scrubber. A click or key
  // breadcrumb loses what an element inside a replay block shows
  // (scrubBlockedUiBreadcrumb). Events, transactions and spans lose the
  // address of a previewed document (withoutDocumentAddresses); breadcrumbs
  // lose it inside the events that send them.
  beforeBreadcrumb: (breadcrumb, hint) =>
    sentryBeforeBreadcrumb(
      scrubBlockedUiBreadcrumb(
        scrubInsightsBreadcrumb(scrubSamlBreadcrumb(breadcrumb), hint),
        hint,
      ),
    ),
  // Standalone SDK span envelopes are sent without beforeSendTransaction.
  beforeSendSpan: (span) =>
    scrubEmbedSecrets(
      withoutDocumentAddresses(scrubInsightsSpan(scrubSamlSpan(span))),
    ),
  beforeSendTransaction: (event) =>
    scrubSentryUserPii(
      sentryScrubEvent(
        withoutDocumentAddresses(
          scrubInsightsEvent(scrubSamlTelemetryEvent(event)),
        ),
      ),
    ),
  // Drop Vite dev-server dep-optimizer artifacts: when Vite re-bundles
  // .vite/deps it forces a reload, and an in-flight dep chunk can transiently
  // be null (e.g. "Cannot read properties of null (reading 'useContext')").
  // These frames only exist under /node_modules/.vite/deps/* in dev, never in a
  // production build, so genuine production errors stay reported.
  beforeSend(event) {
    const fromViteDeps = event?.exception?.values?.some((value) =>
      value?.stacktrace?.frames?.some((frame) =>
        frame?.filename?.includes("/.vite/deps/"),
      ),
    );
    if (fromViteDeps) return null;
    // Drop errors originating entirely inside the rrweb session
    // recorder. These surface as generic "reading 'logs'" TypeErrors thrown
    // from third-party recorder internals (no app frames) and are not
    // actionable application bugs.
    const fromSessionRecorder = event?.exception?.values?.some((value) =>
      value?.stacktrace?.frames?.some((frame) =>
        /recording-registry\.js|session-recording\.js|rrweb-compiled\.js/.test(
          frame?.filename || "",
        ),
      ),
    );
    if (fromSessionRecorder) return null;
    return scrubSentryUserPii(
      sentryScrubEvent(
        withoutDocumentAddresses(
          scrubInsightsEvent(scrubSamlTelemetryEvent(event)),
        ),
      ),
    );
  },
});

// Initialize PostHog (autocapture, session replay, web vitals)
initPostHog();

// Ad pixels are disabled (see the imports above).
// initGoogleAds();
// initReddit();
// initTwitter();

if (
  import.meta.env.DEV &&
  import.meta.env.VITE_ENVIRONMENT === "local" &&
  import.meta.env.VITE_ENABLE_MSW === "true"
) {
  logger.debug("STARTING MOCK SERVER");
  // Loaded only here so the mock server never ships in the first-load bundle.
  importWithRecovery(() => import("./_mock/api/browser"))
    .then(({ worker }) => worker.start({ onUnhandledRequest: "bypass" }))
    .catch((error) => logger.error("Mock server failed to start:", error));
}

// Register service worker in production
if (CURRENT_ENVIRONMENT !== "local" && "serviceWorker" in navigator) {
  const registerServiceWorker = () => {
    navigator.serviceWorker
      .register("/service-worker.js")
      .then((registration) => {
        logger.debug(
          "ServiceWorker registration successful with scope: ",
          registration.scope,
        );
        // Check for updates every 5 minutes
        setInterval(
          () => {
            // Transient CDN/network failures fetching service-worker.js are
            // non-fatal; swallow so they don't surface as unhandled rejections.
            // Guard against a missing registration and a synchronous throw:
            // some browsers (Safari) throw InvalidStateError synchronously from
            // update() when the worker is redundant, which .catch() can't cover.
            try {
              registration?.update().catch((err) => {
                logger.debug("ServiceWorker update check failed:", err);
              });
            } catch (err) {
              logger.debug("ServiceWorker update check threw:", err);
            }
          },
          5 * 60 * 1000,
        );
        // When a new SW is found, activate it immediately
        registration.addEventListener("updatefound", () => {
          const newWorker = registration.installing;
          if (newWorker) {
            newWorker.addEventListener("statechange", () => {
              if (
                newWorker.state === "activated" &&
                navigator.serviceWorker.controller
              ) {
                // New SW activated — old cached chunks are now cleared
                logger.debug("New service worker activated, cache updated");
              }
            });
          }
        });
      })
      .catch((error) => {
        // SW registration/install failures (extension-wrapped "Rejected",
        // transient install errors) are non-actionable. Record a breadcrumb
        // instead of a Sentry error (FRONTEND-1DQ / FRONTEND-13X).
        logger.warn("ServiceWorker registration failed:", error);
      });
  };
  // This module is imported after the page guards run, so the window load
  // event may already have fired by the time it executes.
  if (document.readyState === "complete") {
    registerServiceWorker();
  } else {
    window.addEventListener("load", registerServiceWorker);
  }
}

// ----------------------------------------------------------------------

function ReplayRoute() {
  const { pathname } = useLocation();
  React.useLayoutEffect(() => {
    // Remember token-bearing routes even if Replay loads after this commit.
    noteSentryReplayPath(pathname);
    syncPostHogReplay(pathname);
    // Sentry Replay records nothing on Insights, sign-in and Omega frame pages.
    applyReplayRouteRule(pathname);
  }, [pathname]);
  return null;
}

// Schedule from a committed React tree, then yield the animation frame to paint.
// Replay only buffers from this point; earlier errors still reach Sentry but
// cannot include a replay of the interval before the integration was added.
function AfterFirstPaint() {
  React.useEffect(() => {
    let timer;
    let cancelled = false;
    const frame = requestAnimationFrame(() => {
      timer = setTimeout(() => {
        const client = Sentry.getClient();
        const canStartReplay = () =>
          !cancelled &&
          client === Sentry.getClient() &&
          client?.getTransport() &&
          client.getOptions().enabled !== false &&
          !client.getIntegrationByName("Replay");
        if (!canStartReplay()) return;
        import("./utils/sentry-replay")
          .then(({ createSentryReplay }) => {
            // Recheck after loading: the client may have been disabled or closed.
            if (canStartReplay()) {
              Sentry.addIntegration(createSentryReplay());
              // The first page may already be one Replay must not record.
              applyReplayRouteRule(window.location.pathname);
            }
          })
          .catch((error) =>
            logger.warn("Failed to load Sentry Replay:", error),
          );
      }, 0);
    });
    return () => {
      cancelled = true;
      cancelAnimationFrame(frame);
      clearTimeout(timer);
    };
  }, []);
  return null;
}

const root = ReactDOM.createRoot(document.getElementById("root"));

bootstrapSamlSession();

// With VITE_OMEGA_CONSOLE unset, the Omega products show only where this
// origin's Omega gateway answers (sections/omega/shell/gatewayProbe.js). Ask it
// once as the app boots; the first render does not wait. A set switch ("1",
// "0", "false") asks nothing.
settleOmegaConsoleSwitch();

root.render(
  RUNTIME_CONFIG_MISSING ? (
    <RuntimeConfigMissing />
  ) : (
    <HelmetProvider>
      <AfterFirstPaint />
      {/* Apply location updates synchronously, as react-router 6 did. URL-backed
          state (useUrlState) writes window.location and compares it with the
          router's searchParams; both change in the same render. */}
      <BrowserRouter useTransitions={false}>
        <ReplayRoute />
        <GoogleReCaptchaProvider reCaptchaKey={GOOGLE_SITE_KEY}>
          <Suspense fallback={<SplashScreen />}>
            <App />
          </Suspense>
        </GoogleReCaptchaProvider>
      </BrowserRouter>
    </HelmetProvider>
  ),
);
