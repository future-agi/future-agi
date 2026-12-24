import Box from "@mui/material/Box/Box";
import React, { Suspense, useEffect, useRef, useState } from "react";
import GetStartedHeaderView from "./GetStartedHeaderView";
import SetupStepsView from "./setup-steps/SetupStepsView";
import { useAuthContext } from "src/auth/hooks";
import { getStartedPage } from "./constant";
import axios, { endpoints } from "src/utils/axios";
import { useQuery } from "@tanstack/react-query";
import { menuesConstant } from "./constant";
import { useLocation } from "react-router-dom";
import { useSearchParams } from "src/routes/hooks";
import { ShowComponent } from "src/components/show";
import { Loader } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";
const TryOutFeatures = React.lazy(
  () => import("./try-out-features/TryOutFeatures"),
);
const _GetStartedDemoVideo = React.lazy(() => import("./GetStartedDemoVideo"));

const STEPS_WITH_MODEL_ROUTES = [
  "addKeys",
  "createFirstDataset",
  "createFirstEvaluation",
  "RunFirstExperiment",
];
const ORG_NOT_READY_TIMEOUT_MS = 10_000;
const RETRYABLE_CLIENT_STATUSES = [401, 408, 429];

const shouldRetrySetupStatus = (failureCount, err) =>
  failureCount < 3 &&
  (!err?.statusCode ||
    err.statusCode >= 500 ||
    RETRYABLE_CLIENT_STATUSES.includes(err.statusCode));

const getSetupStatusErrorDetail = (err, isOrgNotReady) => {
  if (
    isOrgNotReady ||
    err?.transportCode === "ERR_NETWORK" ||
    !err?.statusCode
  ) {
    return "Check your connection, then try again.";
  }
  if (
    err.statusCode >= 400 &&
    err.statusCode < 500 &&
    !RETRYABLE_CLIENT_STATUSES.includes(err.statusCode)
  ) {
    return "If this keeps happening, contact your admin.";
  }
  return "This is usually temporary. Try again in a moment.";
};

// The query selector stays pure: React Query may run it while rendering (for
// example with cached data), so it must not navigate or update state.
const selectSetupStatus = (response) => response?.data?.result;

const GetStartedView = () => {
  const { menusList, keySelector } = menuesConstant;
  const location = useLocation();
  const explicitTabOnMountRef = useRef(
    Boolean(new URLSearchParams(location.search).get("tab")),
  );
  const [currentLabel, setQueryParamState] = useSearchParams({
    tab: menusList[0].label,
  });
  const [_showDemoModal, setShowDemoModal] = useState(false);
  const { user: _user } = useAuthContext();
  const { currentOrganizationId: organizationId, isReady: orgContextReady } =
    useOrganization();
  const { currentWorkspaceId: workspaceId } = useWorkspace();
  const hasOrganization = Boolean(organizationId);
  const [orgWaitExpired, setOrgWaitExpired] = useState(false);
  const [hasShownError, setHasShownError] = useState(false);
  const { contactUs: _contactUs, getStartedVideo: _getStartedVideo } =
    getStartedPage;

  const pageLoadedAtRef = useRef(Date.now());
  const retryClickCountRef = useRef(0);
  const hadErrorCardRef = useRef(false);
  const lastReportedErrorAtRef = useRef(0);
  const orgNotReadyReportedRef = useRef(false);
  const totalAttemptsRef = useRef(0);

  const setCurrentLabel = (label) => {
    setQueryParamState({ tab: label });
  };

  useEffect(() => {
    if (hasOrganization) {
      setOrgWaitExpired(false);
      orgNotReadyReportedRef.current = false;
      return undefined;
    }
    const timer = setTimeout(() => {
      setOrgWaitExpired(true);
    }, ORG_NOT_READY_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [hasOrganization]);

  // The organization context is settled but has no organization (its org-list
  // request failed or came back empty): show the fallback card at once instead
  // of waiting out the timeout.
  const orgNotReady =
    !hasOrganization && (orgWaitExpired || Boolean(orgContextReady));

  const {
    data,
    isLoading,
    isError,
    isFetching,
    isStale,
    error,
    failureCount,
    errorUpdatedAt,
    refetch,
  } = useQuery({
    queryKey: ["get-started", "first-checks", organizationId, workspaceId],
    queryFn: ({ signal }) =>
      axios.get(endpoints.getStarted.getTabs, { signal }),
    enabled: hasOrganization,
    staleTime: 2 * 1000,
    retry: shouldRetrySetupStatus,
    meta: { errorHandled: true },
    select: selectSetupStatus,
  });

  useEffect(() => {
    setHasShownError(false);
  }, [organizationId, workspaceId]);

  useEffect(() => {
    if (!hasOrganization || !isError || isFetching || !errorUpdatedAt) return;
    setHasShownError(true);
    if (errorUpdatedAt === lastReportedErrorAtRef.current) return;
    lastReportedErrorAtRef.current = errorUpdatedAt;
    hadErrorCardRef.current = true;
    const attempt = Math.max(failureCount || 1, 1);
    totalAttemptsRef.current += attempt;
    trackPostHogEvent("get_started_setup_status_failed", {
      status_code:
        typeof error?.statusCode === "number" ? error.statusCode : null,
      transport_code:
        typeof error?.transportCode === "string" ? error.transportCode : null,
      attempt,
      retry_click_count: retryClickCountRef.current,
      ms_since_page_load: Math.max(0, Date.now() - pageLoadedAtRef.current),
    });
  }, [
    hasOrganization,
    isError,
    isFetching,
    errorUpdatedAt,
    failureCount,
    error,
  ]);

  useEffect(() => {
    if (hasOrganization || !orgNotReady || orgNotReadyReportedRef.current)
      return;
    orgNotReadyReportedRef.current = true;
    hadErrorCardRef.current = true;
    trackPostHogEvent("get_started_setup_status_failed", {
      status_code: null,
      transport_code: "ORG_NOT_READY",
      attempt: 0,
      retry_click_count: retryClickCountRef.current,
      ms_since_page_load: Math.max(0, Date.now() - pageLoadedAtRef.current),
    });
  }, [hasOrganization, orgNotReady]);

  useEffect(() => {
    if (!data) return;
    setHasShownError(false);
    if (!hadErrorCardRef.current) return;
    hadErrorCardRef.current = false;
    trackPostHogEvent("get_started_setup_status_recovered", {
      attempts: totalAttemptsRef.current + 1,
    });
  }, [data]);

  const handleRetry = () => {
    if (isFetching) return;
    retryClickCountRef.current += 1;
    if (hasOrganization) {
      refetch({ cancelRefetch: false });
      return;
    }
    // No organization to scope the request to. A reload runs the
    // organization context's seeding again, which is what can recover here.
    window.location.reload();
  };

  const showError =
    (hasOrganization && (isError || (hasShownError && isFetching))) ||
    (!hasOrganization && orgNotReady);
  const showLoader =
    !showError && ((!hasOrganization && !orgNotReady) || isLoading);

  const scopeKey = `${organizationId ?? ""}:${workspaceId ?? ""}`;
  const openedStepScopeRef = useRef(null);

  // Open the first incomplete step once per org/workspace visit from fresh
  // checks (waiting if a stale cached value is still being refreshed). Later
  // refetches, such as returning to the tab, keep the step the user chose.
  useEffect(() => {
    if (
      !data ||
      isFetching ||
      isStale ||
      openedStepScopeRef.current === scopeKey
    ) {
      return;
    }
    openedStepScopeRef.current = scopeKey;
    if (explicitTabOnMountRef.current) {
      explicitTabOnMountRef.current = false;
      return;
    }
    const firstIncomplete = menusList.find(
      (item) => !data?.[keySelector[item.label]],
    );
    if (firstIncomplete) setCurrentLabel(firstIncomplete.label);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, isFetching, isStale, scopeKey]);

  // The demo prompt and page-load event happen once per visit.
  const announced = useRef(false);
  useEffect(() => {
    if (!data || announced.current) return;
    announced.current = true;
    if (!Object.values(data).some(Boolean)) {
      if (sessionStorage.getItem("videoShows") !== "yes") {
        sessionStorage.setItem("videoShows", "yes");
        setShowDemoModal(true);
      }
    }
    trackEvent(Events.demoVideoPageLoaded, { [PropertyName.status]: "Loaded" });
  }, [data]);

  // Track step views once setup status has loaded (enum step key only).
  const lastViewedStepRef = useRef(null);
  useEffect(() => {
    if (!data) return;
    const stepKey = keySelector[currentLabel?.tab];
    if (!stepKey || lastViewedStepRef.current === stepKey) return;
    lastViewedStepRef.current = stepKey;
    trackPostHogEvent("get_started_step_viewed", { step: stepKey });
  }, [data, currentLabel?.tab, keySelector]);

  // Track false -> true transitions on first-checks once per step.
  const prevChecksRef = useRef(null);
  const completedStepsReportedRef = useRef(new Set());
  useEffect(() => {
    if (!data) return;
    const prev = prevChecksRef.current;
    if (prev) {
      Object.values(keySelector).forEach((stepKey) => {
        if (
          prev[stepKey] === false &&
          data[stepKey] === true &&
          !completedStepsReportedRef.current.has(stepKey)
        ) {
          completedStepsReportedRef.current.add(stepKey);
          trackPostHogEvent("get_started_step_completed", { step: stepKey });
        }
      });
    }
    prevChecksRef.current = { ...data };
  }, [data, keySelector]);

  const _handleClose = () => {
    setShowDemoModal(false);
  };

  return (
    <Box
      sx={{
        backgroundColor: "background.paper",
        flexDirection: "column",
        // alignItems:'center',
        // justifyContent:'center',
        padding: "16px",
      }}
      overflow={"auto"}
      display={"flex"}
      gap={"24px"}
    >
      <GetStartedHeaderView setShowDemoModal={setShowDemoModal} />
      {/* The steps wait on the setup status; show the one loader meanwhile. */}
      <ShowComponent condition={showLoader}>
        <Loader />
      </ShowComponent>
      <ShowComponent condition={showError}>
        <ErrorState
          title="We couldn't load your setup steps"
          detail={getSetupStatusErrorDetail(
            error,
            !hasOrganization && orgNotReady,
          )}
          onRetry={handleRetry}
          retrying={hasOrganization && isFetching}
        />
      </ShowComponent>
      <ShowComponent condition={Boolean(data)}>
        <SetupStepsView
          setShowDemoModal={setShowDemoModal}
          data={data}
          currentLabel={currentLabel.tab}
          setCurrentLabel={setCurrentLabel}
          refetchChecks={refetch}
        />
        <Suspense>
          <TryOutFeatures
            showModelRoutes={
              !STEPS_WITH_MODEL_ROUTES.includes(currentLabel.tab)
            }
            onAddProviderKey={() => setQueryParamState({ tab: "addKeys" })}
          />
        </Suspense>
      </ShowComponent>
      {/* <Suspense>
        <GetStartedDemoVideo
          showDemoModal={showDemoModal}
          handleClose={handleClose}
          headingTitle={`Welcome Onboard, ${user?.name} 🎉`}
          headingDescription="Get ready to supercharge your AI development"
          viewDockAction={handleClose}
          viewDocTitle="Get started"
          buttonTitle="Book a demo"
          buttonAction={() => window.open(contactUs)}
          videoComponent={
            <div
              style={{
                position: "relative",
                paddingBottom: "calc(53.0625% + 41px)",
                height: 0,
                width: "100%",
              }}
            >
              <iframe
                src={getStartedVideo}
                title="Quick Product Overview | Future AGI"
                frameBorder="0"
                loading="lazy"
                allow="clipboard-write"
                allowFullScreen
                style={{
                  position: "absolute",
                  top: 0,
                  left: 0,
                  width: "100%",
                  height: "100%",
                  colorScheme: "light",
                }}
              />
            </div>
          }
        />
      </Suspense> */}
    </Box>
  );
};

export default GetStartedView;
