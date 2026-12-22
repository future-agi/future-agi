import React, { lazy, Suspense, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useAlertStore } from "./store/useAlertStore";
import { useParams } from "react-router";
import { useSearchParams } from "react-router-dom";
import {
  AlertTableSkeleton,
  EmptyAlertsSkeleton,
} from "./components/AlertSkeletons";

// Eagerly load always-visible components
import SelectProject from "src/sections/alerts/component/SelectProject";
import AlertsListView from "./components/AlertsListView/AlertsListView";
import EmptyAlerts from "./components/EmptyAlerts";
import PageHeader from "src/components/page-header";

// Lazy load modals/drawers (opened on demand)
const ConfirmAlertsDialog = lazy(
  () => import("./components/ConfirmAlertsDialog"),
);
const CreateAlertsDrawer = lazy(
  () => import("./components/CreateAlertsDrawer"),
);

export default function AlertsView({ isMainPage = false }) {
  const {
    openCreateAlerts,
    handleCloseCreateAlert,
    handleStartCreatingAlerts,
    mainPage,
    selectedProject,
    handleProjectChange,
    openSelectProjectModal,
    handleCloseProjectModal,
    handleOpenProjectModal,
    hasData,
    setCurrentTab,
    setHasData,
    initializeWithObserveId,
    handleChangeAlertType,
    prefillMetric,
    setPrefillMetric,
  } = useAlertStore();
  const { observeId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const handledPrefillRef = useRef(null);

  useEffect(() => {
    if (observeId) {
      initializeWithObserveId(observeId);
    }
    return () => {
      setHasData(true);
    };
  }, [initializeWithObserveId, observeId, selectedProject, setHasData]);

  const effectiveMainPage = isMainPage || mainPage;

  useEffect(() => {
    if (searchParams.get("create") !== "1") return;
    const metricTypeParam = searchParams.get("metric_type") || "";
    const metricParam = searchParams.get("metric") || "";
    const signature = `${metricTypeParam}|${metricParam}`;
    if (handledPrefillRef.current === signature) return;
    handledPrefillRef.current = signature;

    if (metricTypeParam) {
      handleChangeAlertType(metricTypeParam);
    }
    if (metricParam) {
      setPrefillMetric(metricParam);
    }
    setCurrentTab(metricTypeParam ? 1 : 0);
    if ((effectiveMainPage || !observeId) && !selectedProject) {
      handleOpenProjectModal();
    } else {
      handleStartCreatingAlerts();
    }

    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete("create");
    nextParams.delete("metric_type");
    nextParams.delete("metric");
    setSearchParams(nextParams, { replace: true });
  }, [
    searchParams,
    setSearchParams,
    handleChangeAlertType,
    setPrefillMetric,
    setCurrentTab,
    effectiveMainPage,
    selectedProject,
    observeId,
    handleOpenProjectModal,
    handleStartCreatingAlerts,
  ]);

  return (
    <Box
      sx={{
        bgcolor: mainPage ? "background.paper" : "transparent",
        height: "100%",
        p: mainPage ? 2 : 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {mainPage && (
        <PageHeader
          title="Alerts"
          description="Get notified on Slack or email when errors, latency, cost or eval scores cross a threshold."
          sx={{ mb: 0 }}
        />
      )}
      {!hasData ? (
        <Suspense fallback={<EmptyAlertsSkeleton mainPage={mainPage} />}>
          <EmptyAlerts
            mainPage={mainPage}
            onStartCreatingAlerts={() => {
              if (mainPage) {
                handleOpenProjectModal();
              } else {
                setCurrentTab(0);
                handleStartCreatingAlerts();
              }
            }}
          />
        </Suspense>
      ) : (
        <Suspense fallback={<AlertTableSkeleton />}>
          <AlertsListView />
        </Suspense>
      )}
      <Suspense>
        <CreateAlertsDrawer
          onClose={handleCloseCreateAlert}
          open={openCreateAlerts}
        />
      </Suspense>
      <Suspense>
        <ConfirmAlertsDialog />
      </Suspense>
      <Suspense>
        <SelectProject
          open={openSelectProjectModal}
          onChange={handleProjectChange}
          value={selectedProject}
          onClose={() => {
            setPrefillMetric("");
            handleCloseProjectModal();
          }}
          onAction={() => {
            setCurrentTab(prefillMetric ? 1 : 0);
            setTimeout(() => {
              handleCloseProjectModal();
              handleStartCreatingAlerts();
            }, 100);
          }}
        />
      </Suspense>
    </Box>
  );
}

AlertsView.propTypes = {
  isMainPage: PropTypes.bool,
};
