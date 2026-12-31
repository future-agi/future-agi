import { Box, Divider, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useMemo } from "react";
import { escapeHtml } from "src/sections/dashboards/widgetUtils";
import ColumnBarChart from "./ChartsContainer/ColumnBarChart";
import { generateComparePromptData, readComparePromptStats } from "./chartData";
import SvgColor from "src/components/svg-color";
import { getUniqueColorPalette } from "src/utils/utils";
import CompareDatasetSummaryIcon from "./CompareDatasetSummaryIcon";
import axios, { endpoints } from "src/utils/axios";
import { useQuery } from "@tanstack/react-query";
import PromptCardLoading from "./Loaders/PromptCardLoading";
import SummaryReadError from "./SummaryReadError";
import { ShowComponent } from "src/components/show";

const headerOptions = [
  {
    id: "1",
    icon: "/assets/icons/summary/database.svg",
    title: "Avg, token size",
    value: 0,
    valueKey: "avg_tokens",
    unit: "",
    backgroundColor: "status.warning.bg",
    color: "status.warning.fg",
  },
  {
    id: "2",
    icon: "/assets/icons/summary/timmer.svg",
    title: "Avg. Response time",
    value: 0,
    valueKey: "avg_time",
    unit: "ms",
    backgroundColor: "status.info.bg",
    color: "status.info.fg",
  },
  {
    id: "3",
    icon: "/assets/icons/summary/dollar.svg",
    title: "Average cost",
    value: 0,
    valueKey: "avg_cost",
    unit: "$",
    backgroundColor: "status.success.bg",
    color: "status.success.fg",
  },
];

const DatasetComparePromptSummary = (props) => {
  const {
    isCompare,
    currentDataset,
    selectedDatasets,
    selectedIndex,
    commonColumn,
    baseColumn,
    selectedDatasetData,
  } = props;

  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: [
      "prompt-compare-Summary",
      "run_prompt",
      selectedDatasets,
      baseColumn,
      commonColumn,
    ],
    queryFn: () => {
      const [primaryDatasetId, ...otherDatasetIds] = selectedDatasets;
      return axios.post(endpoints.dataset.getSummaryTable(primaryDatasetId), {
        dataset_ids: otherDatasetIds,
        common_column_names: commonColumn,
        base_column_name: baseColumn,
        stat_type: "run_prompt",
      });
    },
    select: (data) => readComparePromptStats(data?.data?.result),
    enabled: Boolean(selectedDatasets?.[0]),
    refetchOnMount: true,
    staleTime: 1000,
  });

  const { graphData, headerData } = useMemo(() => {
    if (!data) {
      return { graphData: [], headerData: [] };
    }
    if (!isPending) {
      if (isCompare) {
        const { headerData, graphData } = generateComparePromptData(
          data || {},
          selectedDatasetData,
        );
        return { headerData, graphData };
      }
    }
    const graphData =
      data?.[currentDataset]?.prompts?.map((item) => ({
        name: item.name,
        datasetIndex: selectedIndex,
        value: [
          item.input_token ?? item.inputToken,
          item.output_token ?? item.outputToken,
          item.total_token ?? item.totalToken,
        ],
      })) || [];
    const headerData = [
      {
        datasetName: selectedDatasetData[selectedIndex],
        avg_tokens: data?.[currentDataset]?.avg_tokens,
        avg_cost: data?.[currentDataset]?.avg_cost,
        avg_time: data?.[currentDataset]?.avg_time,
      },
    ];

    return { graphData, headerData };
  }, [
    data,
    isCompare,
    currentDataset,
    selectedDatasetData,
    selectedIndex,
    isPending,
  ]);

  if (isPending) {
    return <PromptCardLoading isCompare />;
  }
  // A failed read is not an empty one.
  if (isError && !data) {
    return <SummaryReadError label="Prompts" error={error} onRetry={refetch} />;
  }
  return (
    <Box display={"flex"} gap={2} flexDirection={"column"} height="97%">
      <ShowComponent condition={graphData?.length > 0}>
        <Box display="flex" gap={2} justifyContent="space-between">
          {headerOptions.map((item) => {
            return (
              <Box
                key={item.id}
                sx={{
                  flex: 1,
                  display: "flex",
                  gap: "12px",
                  flexDirection: "column",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  padding: "12px",
                }}
              >
                <Box
                  sx={{ display: "flex", gap: "12px", alignItems: "center" }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      justifyContent: "center",
                      alignItems: "center",
                      width: "40px",
                      height: "40px",
                      backgroundColor: item.backgroundColor,
                      padding: "12px",
                      borderRadius: "8px",
                    }}
                  >
                    <SvgColor
                      // @ts-ignore
                      src={item.icon}
                      sx={{
                        backgroundColor: item.color,
                        width: "22px",
                        height: "22px",
                      }}
                    />
                  </Box>
                  <Box display={"flex"} flexDirection={"column"} gap={"2px"}>
                    <Typography
                      typography={"m3"}
                      fontWeight={"fontWeightMedium"}
                    >
                      {item.title}
                    </Typography>
                  </Box>
                </Box>
                <Divider orientation="horizontal" />
                {headerData.map((temp, index) => {
                  const currentIndex =
                    selectedIndex || selectedIndex == 0
                      ? selectedIndex
                      : temp.datasetIndex;
                  return (
                    <Box
                      key={index}
                      display="flex"
                      justifyContent={"space-between"}
                    >
                      <Typography
                        typography={"s1"}
                        fontWeight={"fontWeightRegular"}
                        display="flex"
                        gap={1}
                      >
                        <CompareDatasetSummaryIcon index={currentIndex} />
                        {temp.datasetName}
                      </Typography>
                      <Typography
                        typography={"s1"}
                        fontWeight={"fontWeightSemiBold"}
                      >
                        {(() => {
                          const raw = temp?.[item.valueKey];
                          const isMissing =
                            raw === null ||
                            raw === undefined ||
                            raw === "" ||
                            (typeof raw === "number" && !Number.isFinite(raw));
                          if (isMissing) return "unknown";
                          return item.unit === "$"
                            ? `$${raw}`
                            : `${raw}${item.unit || ""}`;
                        })()}
                      </Typography>
                    </Box>
                  );
                })}
              </Box>
            );
          })}
        </Box>
        <Box>
          <ColumnBarChart
            data={graphData}
            graphLabels={["Input", "Output", "Total"]}
            showCustomLegend={false}
            title={{ text: "Avg. token" }}
            legend={{
              show: true,
              onItemClick: {
                toggleDataSeries: false,
              },
              formatter: function (seriesName, opts) {
                let showLabel = "";
                const datasetIndex =
                  selectedIndex || selectedIndex == 0
                    ? selectedIndex
                    : graphData[opts.seriesIndex]?.datasetIndex;
                if (datasetIndex != null && datasetIndex != undefined) {
                  const { tagBackground, tagForeground } =
                    getUniqueColorPalette(datasetIndex);
                  showLabel += `<span style="margin-left: 8px;color:${tagForeground}; background-color:${tagBackground}; width:24px; height:24px; border-radius: 5px; font-size: 11px; font-weight:500; padding: 0px 4px; display: flex; justify-content: center; align-items: center;">${String.fromCharCode(65 + (datasetIndex || 0))}</span>`;
                }
                return `<span style="font-size: 14px;display:flex;gap:8px;align-items: center;">${showLabel} <span>${escapeHtml(seriesName)}</span></span>`;
              },
            }}
            colors={["pink", "orange", "blue", "purple", "green", "red"]}
          />
        </Box>
      </ShowComponent>
      <ShowComponent condition={!graphData || graphData?.length === 0}>
        <Box
          sx={{
            marginTop: "16px",
            borderRadius: "4px",
            backgroundColor: "status.info.bg",
            border: "1px solid",
            borderColor: "status.info.border",
            padding: "12px",
            display: "flex",
            flexDirection: "column",
            gap: 0.5,
          }}
        >
          <Typography
            typography={"s1"}
            fontWeight={"fontWeightSemiBold"}
            color="status.info.fg"
          >
            {isCompare
              ? "No prompt results to compare"
              : "No prompt results for this dataset"}
          </Typography>
          <Typography
            typography={"s3"}
            fontWeight={"fontWeightRegular"}
            color="status.info.fg"
          >
            {isCompare
              ? "Run a prompt on these datasets to compare its tokens, response time and cost here. The Data tab compares the columns side by side."
              : "Run a prompt on it to see its tokens, response time and cost here."}
          </Typography>
        </Box>
      </ShowComponent>
    </Box>
  );
};

export default DatasetComparePromptSummary;

DatasetComparePromptSummary.propTypes = {
  selectedColumns: PropTypes.array,
  isCompare: PropTypes.bool,
  currentDataset: PropTypes.string,
  selectedDatasets: PropTypes.array,
  selectedIndex: PropTypes.number,
  commonColumn: PropTypes.array,
  baseColumn: PropTypes.string,
  selectedDatasetData: PropTypes.array,
};
