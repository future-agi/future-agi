import { isSurfaceShown } from "src/launch/launchSwitch";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import ClassicDatasetSummary from "./ClassicDatasetSummary";
import React, { useEffect, useMemo, useState } from "react";
import { Box, Button, Tab } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { useViewUrlState } from "src/sections/common/ux/viewState";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";
import { SegmentedTabs } from "src/components/tabs/tabs";
import PropTypes from "prop-types";
import { ShowComponent } from "src/components/show";
import EvalCard from "./EvalsCard/EvalsCard";
import FilterSummary from "./FilterSummary";
import Iconify from "src/components/iconify";
import { useGetDatasetDetail } from "src/api/develop/develop-detail";
import { useParams } from "react-router";
import { useSearchParams } from "react-router-dom";
import StyledChip from "./styledChip";
import PropmtCard from "./PromptCard";
import HumanReviewTab from "./HumanReviewTab";
import SplitSelect from "./SplitSelect";
import DatasetVerdictCard from "./DatasetVerdictCard";
import SummaryClassificationCard from "./SummaryClassificationCard";
import {
  flattenEvalStats,
  useAnnotationSummary,
  useEvalStats,
  useSummarySplits,
} from "./summaryApi";

const tabOptions = [
  { label: "Evals", value: "evals", disabled: false },
  { label: "Human review", value: "human", disabled: false },
  { label: "Prompt", value: "prompt", disabled: false },
];

const EnhancedDatasetSummaryTab = ({
  setCurrentTabs,
  datasetId,
  datasetIndex,
}) => {
  const { dataset } = useParams();
  // AS#48: sub-tab, split and filter live in the URL (`stab`, `ssplit`,
  // `sfilter`; `view` and `ui` are reserved app-wide).
  const [vs, setVs] = useViewUrlState({
    stab: "evals",
    ssplit: [],
    sfilter: [],
  });
  const currentTab = tabOptions.some((t) => t.value === vs.stab)
    ? vs.stab
    : "evals";
  const setSplitIds = (ids) => setVs({ ssplit: ids ?? [] });
  const [selectedColumn, setSelectedColumn] = useState([]);
  const [searchParams] = useSearchParams();
  // All numbers respect the dataset version in view (`?version=`).
  const version = searchParams.get("version") || null;
  const activeDatasetId = datasetId || dataset;
  const { splits = [], isLoaded: splitsLoaded = false } =
    useSummarySplits(activeDatasetId);
  // A split id the loaded list does not know (deleted, or from another
  // dataset) would make every scoped read fail; it is dropped from the
  // reads and the URL. While the list loads the URL selection is used as is.
  const urlSplitIds = vs.ssplit;
  const splitIds = useMemo(
    () =>
      splitsLoaded
        ? urlSplitIds.filter((id) => splits.some((s) => s.id === id))
        : urlSplitIds,
    [splitsLoaded, splits, urlSplitIds],
  );
  const hasUnknownSplit = splitIds.length !== urlSplitIds.length;
  useEffect(() => {
    if (hasUnknownSplit) setVs({ ssplit: splitIds });
  }, [hasUnknownSplit, splitIds, setVs]);
  const scoped = Boolean(splitIds?.length || version);
  const annotation = useAnnotationSummary(activeDatasetId, {
    splitIds,
    version,
  });

  const { data } = useGetDatasetDetail(
    activeDatasetId,
    {},
    { column_config_only: true },
  );
  // IT-R5 G2 P4 (budget ≤ 18 controls): Human review is offered only when
  // there is review to show (the URL still opens it). Evals and Prompt are
  // always offered, as in production; Prompt with no Run Prompt column opens
  // its "No prompts added" view. annotation-summary answers labels, annotators
  // and a header; `review` and `judge_agreement` are optional extras.
  const review = annotation.data?.review;
  const hasReview =
    !annotation.data ||
    (annotation.data.labels?.length ?? 0) > 0 ||
    (annotation.data.annotators?.length ?? 0) > 0 ||
    (review?.reviewed_rows ?? 0) > 0 ||
    Boolean(review?.queue) ||
    (annotation.data?.judge_agreement?.length ?? 0) > 0;
  const shownTabs = tabOptions.filter(
    (t) =>
      t.value === currentTab ||
      t.value === "evals" ||
      t.value === "prompt" ||
      (t.value === "human" && hasReview),
  );

  const allListItem = data?.column_config?.filter((item) => {
    if (currentTab === "evals") {
      return (
        item.origin_type !== "evaluation" &&
        item.origin_type !== "optimisation" &&
        item.origin_type !== "optimisation_evaluation" &&
        item.origin_type !== "evaluation_reason"
      );
    } else if (currentTab === "prompt") {
      return item.origin_type === "run_prompt";
    } else {
      return false;
    }
  });
  const setAppliedFilter = (list) =>
    setVs({ sfilter: (list ?? []).map((i) => i.id).filter(Boolean) });
  // Toggle only the clicked id against the URL selection, so ids that cannot
  // be resolved yet (eval read loading, failed or refused) are kept.
  const onFilterChange = (item) => {
    const pre = vs.sfilter ?? [];
    const next = pre.includes(item.id)
      ? pre.filter((id) => id !== item.id)
      : [...pre, item.id];
    setSelectedColumn((allListItem ?? []).filter((i) => next.includes(i.id)));
    setVs({ sfilter: next });
  };

  const handleApplyFilter = () => {
    setAppliedFilter([...selectedColumn]);
  };

  const changeTab = (e, value) => {
    setSelectedColumn([]);
    setVs({ stab: value, sfilter: [] });
  };

  const evals = useEvalStats(activeDatasetId, { splitIds, version });
  const evalsSummary = evals.isError ? undefined : evals.data;
  const evalOrder = useMemo(
    () => flattenEvalStats(evalsSummary).map((r) => r.id),
    [evalsSummary],
  );

  // IT-R5 G2 P4: no evals of its own yet (the Evals tab shows the empty
  // state and the borrowed experiment table instead).
  const noEvalsYet =
    currentTab === "evals" &&
    Array.isArray(evalsSummary) &&
    evalsSummary.length === 0;

  const updatedEvalsSummary = evalsSummary?.map((e) => {
    return {
      ...e,
      origin_type: "evaluation",
    };
  });
  const columnLists = useMemo(() => {
    const safeAllListItem = Array.isArray(allListItem) ? allListItem : [];
    const safeUpdatedEvalsSummary = Array.isArray(updatedEvalsSummary)
      ? updatedEvalsSummary
      : [];

    if (currentTab === "evals") {
      return [...safeAllListItem, ...safeUpdatedEvalsSummary];
    }

    return safeAllListItem;
  }, [currentTab, allListItem, updatedEvalsSummary]);
  const appliedFilter = useMemo(
    () =>
      (vs.sfilter ?? [])
        .map((id) => columnLists.find((c) => c.id === id))
        .filter(Boolean),
    [vs.sfilter, columnLists],
  );
  return (
    <Box
      className="ag-theme-quartz"
      sx={{
        flex: 1,
        padding: "12px",
      }}
    >
      <Box
        display="flex"
        justifyContent="space-between"
        sx={{ pr: FAB_GUTTER_PB }}
      >
        <Box sx={{ mb: 2, ...(shownTabs.length < 2 && { display: "none" }) }}>
          <SegmentedTabs value={currentTab} onChange={changeTab}>
            {shownTabs.map((tab) => (
              <Tab
                key={tab.value}
                label={tab.label}
                value={tab.value}
                disabled={tab.disabled}
              />
            ))}
          </SegmentedTabs>
        </Box>

        {/* IT-R5 G2 P4: Split and Filter only once there is data, or while
            a split/version/filter is active so the user can always clear it. */}
        <Box
          display={
            noEvalsYet && !scoped && appliedFilter.length === 0
              ? "none"
              : "flex"
          }
          gap={1}
          alignItems="flex-start"
        >
          <SplitSelect
            splits={splits}
            value={splitIds}
            onChange={setSplitIds}
          />
          {currentTab === "human" && (
            <CustomTooltip
              show
              size="small"
              placement="top"
              title="Filter applies to the Evals tab only. Narrow human review with Split."
            >
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled
                  startIcon={<Iconify icon="solar:filter-linear" width={14} />}
                >
                  Filter
                </Button>
              </span>
            </CustomTooltip>
          )}
          {currentTab !== "human" && (
            <FilterSummary
              columnLists={columnLists}
              handleApplyFilter={handleApplyFilter}
              selectedColumn={selectedColumn}
              setSelectedColumn={setSelectedColumn}
              appliedFilter={appliedFilter}
            />
          )}
        </Box>
      </Box>
      <Box
        sx={{
          overflow: "auto",
          height: "calc(100vh - 200px)",
          // The Falcon bubble never covers a number (bottom + right gutter).
          pb: FAB_GUTTER_PB,
          pr: FAB_GUTTER_PB,
        }}
      >
        {/* IT-R5 G2 P4: the dataset answers first. */}
        {!scoped && <DatasetVerdictCard datasetId={activeDatasetId} />}
        {!scoped && currentTab === "evals" && (
          <Box sx={{ mb: 2, "&:empty": { display: "none" } }}>
            <SummaryClassificationCard datasetId={activeDatasetId} />
          </Box>
        )}
        <Box
          display={appliedFilter.length ? "flex" : "none"}
          gap={2}
          marginBottom={2}
        >
          {appliedFilter.map((item) => (
            <StyledChip
              key={item.id}
              label={item.name}
              deleteIcon={
                <Iconify icon="solar:close-linear" width="14px" height="14px" />
              }
              onDelete={() => onFilterChange(item)}
            />
          ))}
        </Box>
        <ShowComponent condition={currentTab === "evals"}>
          <EvalCard
            setCurrentTab={setCurrentTabs}
            selectedColumns={appliedFilter
              ?.filter((e) => e.origin_type !== "evaluation")
              ?.map((item) => item.id)}
            datasetId={datasetId}
            selectedEvals={appliedFilter
              ?.filter((e) => e.origin_type === "evaluation")
              ?.map((e) => e?.id)}
            datasetIndex={datasetIndex}
            splitIds={splitIds}
            version={version}
            agreement={
              annotation.isError ? null : annotation.data?.judge_agreement
            }
          />
        </ShowComponent>
        <ShowComponent condition={currentTab === "human"}>
          <HumanReviewTab
            datasetId={datasetId || dataset}
            summary={annotation.data}
            isLoading={annotation.isLoading}
            isError={annotation.isError}
            error={annotation.error}
            onRetry={annotation.refetch}
            splitIds={splitIds}
            version={version}
            evalOrder={evalOrder}
            setCurrentTab={setCurrentTabs}
          />
        </ShowComponent>
        <ShowComponent condition={currentTab === "prompt"}>
          <PropmtCard
            setCurrentTab={setCurrentTabs}
            selectedColumns={appliedFilter?.map((item) => item.source_id)}
            datasetId={datasetId}
            datasetIndex={datasetIndex}
            splitIds={splitIds}
            version={version}
          />
        </ShowComponent>
      </Box>
    </Box>
  );
};

EnhancedDatasetSummaryTab.propTypes = {
  setCurrentTabs: PropTypes.func,
  datasetId: PropTypes.string,
  datasetIndex: PropTypes.number,
};

export default function DatasetSummaryTab(props) {
  const runCatalogOffered = isDevelopEndpointOffered(
    endpoints?.develop?.datasetRuns?.list,
  );
  return isSurfaceShown("dataset.tab.summary") && runCatalogOffered ? (
    <EnhancedDatasetSummaryTab {...props} />
  ) : (
    <ClassicDatasetSummary {...props} />
  );
}
