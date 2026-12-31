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
import { AllowedEvalSpanTypes } from "src/utils/constant";
import { enqueueSnackbar } from "notistack";
import {
  VIEWER_CANT_CREATE_ALERTS,
  useCanCreateAlerts,
} from "src/sections/projects/runPermission";

// Lazy load modals/drawers (opened on demand)
const ConfirmAlertsDialog = lazy(
  () => import("./components/ConfirmAlertsDialog"),
);
const CreateAlertsDrawer = lazy(
  () => import("./components/CreateAlertsDrawer"),
);

const KNOWN_SPAN_TYPES = new Set(
  AllowedEvalSpanTypes.map((t) => String(t.value).toLowerCase()),
);
const MAX_PREFILL_FILTER_ITEMS = 20;
const MAX_PREFILL_NOTICES = 8;
const MAX_PREFILL_NOTICE_LENGTH = 200;

export function parsePrefillFilters(raw) {
  if (!raw || typeof raw !== "string") return null;
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }

    const observationType = [];
    const seenObs = new Set();
    if (Array.isArray(parsed.observation_type)) {
      for (const item of parsed.observation_type) {
        if (observationType.length >= MAX_PREFILL_FILTER_ITEMS) break;
        if (typeof item !== "string") continue;
        const normalized = item.trim().toLowerCase();
        if (
          normalized &&
          KNOWN_SPAN_TYPES.has(normalized) &&
          !seenObs.has(normalized)
        ) {
          seenObs.add(normalized);
          observationType.push(normalized);
        }
      }
    }

    const spanAttributesFilters = [];
    if (Array.isArray(parsed.span_attributes_filters)) {
      for (const item of parsed.span_attributes_filters) {
        if (spanAttributesFilters.length >= MAX_PREFILL_FILTER_ITEMS) break;
        if (!item || typeof item !== "object" || Array.isArray(item)) continue;
        const columnId =
          typeof item.column_id === "string" ? item.column_id.trim() : "";
        const config = item.filter_config;
        if (
          !columnId ||
          !config ||
          typeof config !== "object" ||
          Array.isArray(config)
        ) {
          continue;
        }
        const filterType =
          typeof config.filter_type === "string" && config.filter_type.trim()
            ? config.filter_type.trim()
            : "text";
        const filterOp =
          typeof config.filter_op === "string" && config.filter_op.trim()
            ? config.filter_op.trim()
            : "equals";
        const filterValue = config.filter_value;
        const isPrimitiveOrArray =
          filterValue === undefined ||
          filterValue === null ||
          typeof filterValue === "string" ||
          typeof filterValue === "number" ||
          typeof filterValue === "boolean" ||
          (Array.isArray(filterValue) &&
            filterValue.every(
              (v) =>
                typeof v === "string" ||
                typeof v === "number" ||
                typeof v === "boolean",
            ));
        if (!isPrimitiveOrArray) continue;
        spanAttributesFilters.push({
          column_id: columnId,
          filter_config: {
            filter_type: filterType,
            filter_op: filterOp,
            filter_value: filterValue ?? "",
            col_type: "SPAN_ATTRIBUTE",
          },
        });
      }
    }

    if (observationType.length === 0 && spanAttributesFilters.length === 0) {
      return null;
    }
    return {
      ...(observationType.length > 0 && { observation_type: observationType }),
      ...(spanAttributesFilters.length > 0 && {
        span_attributes_filters: spanAttributesFilters,
      }),
    };
  } catch {
    return null;
  }
}

export function parsePrefillNotices(raw) {
  if (!raw || typeof raw !== "string") return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const notices = [];
    for (const item of parsed) {
      if (notices.length >= MAX_PREFILL_NOTICES) break;
      if (typeof item !== "string") continue;
      const trimmed = item.trim().slice(0, MAX_PREFILL_NOTICE_LENGTH);
      if (trimmed) notices.push(trimmed);
    }
    return notices;
  } catch {
    return [];
  }
}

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
    prefillMetricType,
    setPrefillMetricType,
    prefillMetric,
    setPrefillMetric,
    setPrefillName,
    setPrefillFilters,
    setPrefillNotices,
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
  const canCreateAlerts = useCanCreateAlerts();

  useEffect(() => {
    if (searchParams.get("create") !== "1") return;
    const metricTypeParam = searchParams.get("metric_type") || "";
    const metricParam = searchParams.get("metric") || "";
    const projectParam = searchParams.get("project") || "";
    const nameParam = searchParams.get("name") || "";
    const filtersParam = searchParams.get("filters") || "";
    const noticesParam = searchParams.get("prefill_notice") || "";
    const signature = `${metricTypeParam}|${metricParam}|${projectParam}|${nameParam}|${filtersParam}|${noticesParam}`;
    if (handledPrefillRef.current === signature) return;
    handledPrefillRef.current = signature;

    const clearPrefillParams = () => {
      const nextParams = new URLSearchParams(searchParams);
      nextParams.delete("create");
      nextParams.delete("metric_type");
      nextParams.delete("metric");
      nextParams.delete("project");
      nextParams.delete("name");
      nextParams.delete("filters");
      nextParams.delete("prefill_notice");
      setSearchParams(nextParams, { replace: true });
    };

    if (!canCreateAlerts) {
      enqueueSnackbar(VIEWER_CANT_CREATE_ALERTS, { variant: "info" });
      clearPrefillParams();
      return;
    }

    if (projectParam) {
      handleProjectChange(projectParam);
    }
    if (metricTypeParam) {
      handleChangeAlertType(metricTypeParam);
      setPrefillMetricType(metricTypeParam);
    }
    if (metricParam) {
      setPrefillMetric(metricParam);
    }
    if (nameParam) {
      setPrefillName(nameParam);
    }
    const parsedFilters = parsePrefillFilters(filtersParam);
    if (parsedFilters) {
      setPrefillFilters(parsedFilters);
    }
    const parsedNotices = parsePrefillNotices(noticesParam);
    if (parsedNotices.length > 0) {
      setPrefillNotices(parsedNotices);
    }
    setCurrentTab(metricTypeParam ? 1 : 0);
    const effectiveProject = projectParam || selectedProject;
    if ((effectiveMainPage || !observeId) && !effectiveProject) {
      handleOpenProjectModal();
    } else {
      handleStartCreatingAlerts();
    }

    clearPrefillParams();
  }, [
    searchParams,
    setSearchParams,
    canCreateAlerts,
    handleProjectChange,
    handleChangeAlertType,
    setPrefillMetricType,
    setPrefillMetric,
    setPrefillName,
    setPrefillFilters,
    setPrefillNotices,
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
        bgcolor: effectiveMainPage ? "background.paper" : "transparent",
        height: "100%",
        p: effectiveMainPage ? 2 : 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {effectiveMainPage && (
        <PageHeader
          title="Alerts"
          description="Get notified on Slack or email when errors, latency, cost or eval scores cross a threshold."
          sx={{ mb: 0 }}
        />
      )}
      {!hasData ? (
        <Suspense
          fallback={<EmptyAlertsSkeleton mainPage={effectiveMainPage} />}
        >
          <EmptyAlerts
            mainPage={effectiveMainPage}
            onStartCreatingAlerts={() => {
              if (effectiveMainPage) {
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
          <AlertsListView
            isMainPage={effectiveMainPage}
            projectId={observeId}
          />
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
            setPrefillMetricType("");
            setPrefillMetric("");
            setPrefillName("");
            setPrefillFilters(null);
            setPrefillNotices([]);
            handleCloseProjectModal();
          }}
          onAction={() => {
            setCurrentTab(prefillMetric || prefillMetricType ? 1 : 0);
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
