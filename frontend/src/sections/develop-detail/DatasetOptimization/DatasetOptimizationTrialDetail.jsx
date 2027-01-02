import React, { useState, useMemo } from "react";
import {
  Alert,
  Box,
  Typography,
  Breadcrumbs,
  Button,
  Stack,
  Switch,
  Tab,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import axios, { endpoints } from "src/utils/axios";
import SvgColor from "src/components/svg-color";
import { ShowComponent } from "src/components/show";
import PropTypes from "prop-types";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import CustomTooltip from "src/components/tooltip";
// Import shared components from simulation
import EvalCellRenderer from "src/sections/test-detail/CellRenderers/EvalCellRenderer";
import PromptTooltip from "src/sections/test-detail/FixMyAgentDrawer/OptimizationResults/CellRenderers/PromptTooltip";
import Growth from "src/sections/test-detail/FixMyAgentDrawer/OptimizationResults/Growth";
import PromptPanel from "src/sections/test-detail/FixMyAgentDrawer/OptimizationDetail/PrompDetails/PromptPanel";
import PromptDiffView from "src/sections/test-detail/FixMyAgentDrawer/OptimizationDetail/PrompDetails/PromptDiffView";
import { SegmentedTabs } from "src/components/tabs/tabs";
import ContentSkeleton from "src/components/content-skeleton";

/**
 * Column configuration function matching simulation's getTrialItemsColumnConfig.
 * Handles both evaluation columns (with EvalCellRenderer) and text columns (with tooltips).
 * Handles both evaluation columns (with EvalCellRenderer) and text columns (with tooltips).
 */
const getTrialItemsColumnConfig = (columnConfig) => {
  if (!columnConfig || !Array.isArray(columnConfig)) return [];

  return columnConfig.map((column) => {
    // Evaluation columns are those that are not input_text or output_text
    const isEvaluationColumn =
      column.id !== "id" &&
      column.id !== "input_text" &&
      column.id !== "output_text";

    if (isEvaluationColumn) {
      return {
        field: column.id,
        headerName: column.name,
        minWidth: 150,
        cellRenderer: EvalCellRenderer,
        valueGetter: (params) => {
          // For UUID-based eval columns, the key stays the same (no conversion needed)
          const value = params.data?.[column.id];
          if (value == null) {
            return { type: "score", value: null };
          }
          return {
            type: "score",
            value: typeof value === "number" ? value : parseFloat(value),
          };
        },
        cellStyle: {
          padding: 0,
        },
      };
    }

    // Text columns (input_text, output_text)
    return {
      field: column.id,
      headerName: column.name,
      wrapText: true,
      flex: 1,
      minWidth: 400,
      tooltipComponent: PromptTooltip,
      tooltipValueGetter: ({ data }) => {
        const value = data?.[column.id];
        // Handle JSON objects in inputText
        if (typeof value === "object") {
          return JSON.stringify(value, null, 2);
        }
        return value;
      },
      valueFormatter: (params) => {
        // Handle JSON objects in inputText
        if (typeof params.value === "object") {
          return JSON.stringify(params.value, null, 2);
        }
        return params.value;
      },
      cellStyle: {
        lineHeight: 1.5,
      },
    };
  });
};

const DatasetOptimizationTrialDetail = ({
  optimizationId,
  trialId,
  onBack,
  onBackToList,
}) => {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
  const [showDiff, setShowDiff] = useState(false);
  const [activeTab, setActiveTab] = useState("prompt");

  const tabs = [
    { value: "prompt", label: "Prompt" },
    { value: "trial-items", label: "Trial Items" },
  ];

  const handleTabChange = (_event, newValue) => {
    setActiveTab(newValue);
  };

  // Fetch trial prompt data
  const {
    data: trialData,
    isLoading,
    isError: isTrialError,
    error: trialError,
    refetch: refetchTrial,
  } = useQuery({
    queryKey: ["dataset-optimization-trial-prompt", optimizationId, trialId],
    queryFn: async () => {
      const response = await axios.get(
        endpoints.develop.datasetOptimization.trialPrompt(
          optimizationId,
          trialId,
        ),
      );
      return response.data?.result || response.data;
    },
    enabled: !!optimizationId && !!trialId,
    retry: false,
  });

  // Fetch full trial detail (for future use)
  const { data: _trialDetail } = useQuery({
    queryKey: ["dataset-optimization-trial-detail", optimizationId, trialId],
    queryFn: async () => {
      const response = await axios.get(
        endpoints.develop.datasetOptimization.trialDetail(
          optimizationId,
          trialId,
        ),
      );
      return response.data?.result || response.data;
    },
    enabled: !!optimizationId && !!trialId,
    retry: false,
  });

  // Fetch trial scenarios (trial items) - matching simulation's pattern
  const {
    data: trialScenarios,
    isError: isScenariosError,
    error: scenariosError,
    refetch: refetchScenarios,
  } = useQuery({
    queryKey: ["dataset-optimization-trial-scenarios", optimizationId, trialId],
    queryFn: async () => {
      const response = await axios.get(
        endpoints.develop.datasetOptimization.trialScenarios(
          optimizationId,
          trialId,
        ),
      );
      return response.data?.result || response.data;
    },
    enabled: !!optimizationId && !!trialId && activeTab === "trial-items",
    retry: false,
  });

  // Column definitions for trial items grid - using simulation's pattern
  const trialItemsColumnDefs = useMemo(() => {
    return getTrialItemsColumnConfig(trialScenarios?.column_config);
  }, [trialScenarios?.column_config]);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      sortable: true,
      filter: false,
      resizable: true,
      suppressMenu: true,
    }),
    [],
  );

  if (isLoading) {
    return (
      <Box sx={{ p: 3, display: "flex", justifyContent: "center" }}>
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  if (isTrialError) {
    const errorStatus =
      trialError?.response?.status ?? trialError?.statusCode;
    return (
      <Stack spacing={2} alignItems="flex-start" sx={{ p: 2, pt: 0 }}>
        <Breadcrumbs
          sx={{
            "& .MuiBreadcrumbs-separator": {
              marginLeft: 0,
              marginRight: 0,
            },
          }}
          separator={
            <SvgColor
              src="/assets/icons/custom/lucide--chevron-right.svg"
              sx={{ width: 14, height: 14, bgcolor: "text.primary" }}
            />
          }
        >
          <Button
            size="small"
            variant="text"
            onClick={onBackToList}
            sx={{ color: "text.secondary" }}
          >
            Optimization Runs
          </Button>
          <Button
            size="small"
            variant="text"
            onClick={onBack}
            sx={{ color: "text.secondary" }}
          >
            Optimization Detail
          </Button>
        </Breadcrumbs>
        <Alert severity="error" sx={{ maxWidth: 560, width: "100%" }}>
          {trialError?.response?.data?.detail ||
            trialError?.response?.data?.result ||
            trialError?.response?.data?.message ||
            trialError?.message ||
            "Couldn't load trial details."}
        </Alert>
        <Stack direction="row" spacing={1}>
          <Button variant="outlined" size="small" onClick={onBack}>
            Back to Run
          </Button>
          {errorStatus !== 404 && errorStatus !== 403 && (
            <Button
              variant="contained"
              size="small"
              onClick={() => refetchTrial()}
            >
              Retry
            </Button>
          )}
        </Stack>
      </Stack>
    );
  }

  // Get trial name from API response
  const trialName = trialData?.trialName || trialData?.trial_name;
  const optimizationName =
    trialData?.optimization_name ?? trialData?.optimizationName;
  const scorePercentageChange =
    trialData?.scorePercentageChange || trialData?.score_percentage_change;
  const basePrompt = trialData?.basePrompt || trialData?.base_prompt;
  const trialPrompt = trialData?.trialPrompt || trialData?.trial_prompt;

  return (
    <Box
      sx={{
        height: "100%",
        padding: 2,
        gap: 2,
        width: "100%",
        display: "flex",
        flexDirection: "column",
        paddingTop: 0,
      }}
    >
      {/* Breadcrumb navigation */}
      <Breadcrumbs
        sx={{
          "& .MuiBreadcrumbs-separator": {
            marginLeft: 0,
            marginRight: 0,
          },
        }}
        separator={
          <SvgColor
            src="/assets/icons/custom/lucide--chevron-right.svg"
            sx={{ width: 14, height: 14, bgcolor: "text.primary" }}
          />
        }
      >
        <Button
          size="small"
          variant="text"
          onClick={onBackToList}
          sx={{ color: "text.secondary" }}
        >
          Optimization Runs
        </Button>
        <Button
          size="small"
          variant="text"
          onClick={onBack}
          sx={{ color: "text.secondary" }}
        >
          {optimizationName ?? "..."}
        </Button>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
          sx={{ px: "10px" }}
        >
          {trialName}
        </Typography>
      </Breadcrumbs>

      {/* Trial Info - matching simulation */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
        <Typography typography="m3" fontWeight="fontWeightSemiBold">
          {trialName}
        </Typography>
        <Box sx={{ display: "flex", gap: 1 }}>
          <Typography typography="s1">
            Optimization Name: {optimizationName}
          </Typography>
          <Growth
            value={scorePercentageChange}
            getText={(value) => {
              if (value > 0) {
                return `+${value} pts improved from baseline prompt`;
              } else if (value < 0) {
                return `${value} pts degraded from baseline prompt`;
              } else {
                return `No change from baseline prompt`;
              }
            }}
          />
        </Box>
      </Box>

      {/* Tabs - matching simulation's styled tabs */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
        }}
      >
        <Box sx={{ mb: 1.5 }}>
          <SegmentedTabs value={activeTab} onChange={handleTabChange}>
            {tabs.map((tab) => (
              <Tab key={tab.value} label={tab.label} value={tab.value} />
            ))}
          </SegmentedTabs>
        </Box>
        <ShowComponent condition={activeTab === "prompt"}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Switch
              size="small"
              checked={showDiff}
              onChange={() => {
                setShowDiff((v) => !v);
              }}
            />
            <Typography typography="s1">Show Diff</Typography>
            <CustomTooltip
              show
              title="Shows the difference between Agent Prompt vs Optimized Agent Prompt"
              placement="bottom"
              arrow
              type="black"
              size="small"
            >
              <SvgColor
                src="/assets/icons/ic_info.svg"
                sx={{ width: 14, height: 14 }}
              />
            </CustomTooltip>
          </Box>
        </ShowComponent>
      </Box>

      {/* Tab Content */}
      <Box
        sx={{
          flex: 1,
          overflowY: "auto",
        }}
      >
        {/* Prompt Tab - using simulation's PromptPanel */}
        <ShowComponent condition={activeTab === "prompt"}>
          {showDiff ? (
            <PromptDiffView
              originalPrompt={basePrompt}
              optimizedPrompt={trialPrompt}
            />
          ) : (
            <Box sx={{ display: "flex", gap: 1, height: "100%" }}>
              <Box sx={{ flex: 1 }}>
                <PromptPanel
                  title="OPTIMIZED AGENT PROMPT"
                  prompt={trialPrompt}
                />
              </Box>
            </Box>
          )}
        </ShowComponent>

        {/* Trial Items Tab - matching simulation's TrialItems component */}
        <ShowComponent condition={activeTab === "trial-items"}>
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 2,
              height: "100%",
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                backgroundColor: "status.info.bg",
                paddingX: "12px",
                paddingY: "4px",
                borderRadius: "4px",
              }}
            >
              <SvgColor
                src="/assets/icons/ic_info.svg"
                sx={{ width: 14, height: 14, color: "status.info.fg" }}
              />
              <Typography typography="s2">
                Iterations ran to optimize the prompt
              </Typography>
            </Box>
            {isScenariosError ? (
              <Stack spacing={1.5} alignItems="flex-start">
                <Alert severity="error">
                  {scenariosError?.response?.data?.detail ||
                    scenariosError?.response?.data?.result ||
                    scenariosError?.response?.data?.message ||
                    scenariosError?.message ||
                    "Couldn't load trial items."}
                </Alert>
                <Button
                  variant="outlined"
                  size="small"
                  onClick={() => refetchScenarios()}
                >
                  Retry
                </Button>
              </Stack>
            ) : (
              <>
                <Typography typography="s1" fontWeight="fontWeightMedium">
                  Trial Items : {trialScenarios?.table?.length || 0}
                </Typography>
                <Box sx={{ width: "100%", flex: 1, minHeight: 0 }}>
                  <AgGridReact
                    theme={agTheme}
                    rowHeight={100}
                    rowSelection={undefined}
                    columnDefs={trialItemsColumnDefs}
                    defaultColDef={defaultColDef}
                    pagination={true}
                    paginationPageSizeSelector={false}
                    rowData={trialScenarios?.table || []}
                    getRowId={({ data }) => data.id}
                    paginationPageSize={10}
                    tooltipShowDelay={200}
                    tooltipInteraction={true}
                  />
                </Box>
              </>
            )}
          </Box>
        </ShowComponent>
      </Box>
    </Box>
  );
};

DatasetOptimizationTrialDetail.propTypes = {
  optimizationId: PropTypes.string.isRequired,
  trialId: PropTypes.string.isRequired,
  onBack: PropTypes.func.isRequired,
  onBackToList: PropTypes.func.isRequired,
};

export default DatasetOptimizationTrialDetail;
