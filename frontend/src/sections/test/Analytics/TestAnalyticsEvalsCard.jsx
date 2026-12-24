import PropTypes from "prop-types";
import React, { lazy, Suspense, useMemo } from "react";
import { Box, Typography } from "@mui/material";
import { ShowComponent } from "src/components/show";
import Iconify from "src/components/iconify";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  generateCompareEvalData,
  getChartData,
  getPassFailChartData,
  readCompareEvalStats,
} from "src/sections/develop-detail/DatasetSummaryTab/chartData";
import CompareDatasetSummaryIcon from "src/sections/develop-detail/DatasetSummaryTab/CompareDatasetSummaryIcon";
import { useParams } from "react-router";
import { useSelectedExecutionsStore } from "../states";
import SummaryReadError from "src/sections/develop-detail/DatasetSummaryTab/SummaryReadError";
import EvalsCardLoading from "src/sections/develop-detail/DatasetSummaryTab/Loaders/EvalsCardLoading";
import { OutputTypes } from "../../common/DevelopCellRenderer/CellRenderers/cellRendererHelper";
import { buildRadarData } from "./radarData";

const RedarChart = lazy(
  () =>
    import(
      "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer/RedarChart"
    ),
);
const ColumnBarChart = lazy(
  () =>
    import(
      "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer/ColumnBarChart"
    ),
);
const DonutChart = lazy(
  () =>
    import(
      "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer/DonutChart"
    ),
);
const StackBarChart = lazy(
  () =>
    import(
      "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer/StackBarChart"
    ),
);
const AreaChartWrapper = lazy(
  () =>
    import(
      "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer/AreaChartWrapper"
    ),
);

const TestAnalyticsEvalsCard = (props) => {
  const { selectedIndex } = props;

  const isCompare = selectedIndex === null;

  const { selectedExecutions } = useSelectedExecutionsStore();

  const { testId } = useParams();

  const executionIds = useMemo(
    () => selectedExecutions.map((e) => e.id),
    [selectedExecutions],
  );

  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: ["test-compare-summary", testId, executionIds],
    queryFn: () => {
      return axios.get(endpoints.testExecutions.compareSummary(testId), {
        params: {
          execution_ids: JSON.stringify(executionIds),
        },
      });
    },
    select: (data) => readCompareEvalStats(data?.data?.result),
    staleTime: 1000,
    refetchOnMount: true,
    enabled: executionIds?.length > 0,
  });

  const graphData = useMemo(() => {
    if (!isPending) {
      if (isCompare) {
        return generateCompareEvalData(data || {});
      } else {
        return data?.[selectedExecutions[selectedIndex]?.id] || [];
      }
    }
  }, [data, isCompare, isPending, selectedExecutions, selectedIndex]);

  const redarChart = useMemo(
    () => buildRadarData({ data, graphData, isCompare }),
    [graphData, isCompare, data],
  );

  const compareRadarProps = useMemo(() => {
    if (!isCompare || !redarChart || Object.keys(redarChart).length === 0)
      return null;
    const evalsData = Object.values(redarChart);
    const label = evalsData.map((temp) => temp?.[0]?.name || "");
    const result = evalsData[0].map((_, i) =>
      evalsData.map((o) => o[i]?.average),
    );
    return {
      data: result.map((item, ind) => ({
        name: `dataset_${ind}`,
        value: item,
      })),
      graphLabels: label,
    };
  }, [redarChart, isCompare]);

  if (isPending) {
    return (
      <Box
        className="ag-theme-quartz"
        sx={{
          flex: 1,
        }}
      >
        <EvalsCardLoading isCompare />
      </Box>
    );
  }

  // A failed read is not an empty one.
  if (isError && !data) {
    return (
      <Box sx={{ flex: 1, padding: "12px" }}>
        <SummaryReadError label="Evaluations" error={error} onRetry={refetch} />
      </Box>
    );
  }

  return (
    <Box
      className="ag-theme-quartz"
      sx={{
        flex: 1,
        padding: "12px",
      }}
    >
      <Suspense fallback={<EvalsCardLoading isCompare={isCompare} />}>
        <Box display={"flex"} gap={2} flexDirection={"column"} height="97%">
          <ShowComponent condition={graphData?.length > 0}>
            <ShowComponent condition={isCompare}>
              {Object.keys(redarChart)?.length > 0 && (
                <Box display={"flex"} gap={2} flexWrap={"wrap"}>
                  <Box
                    sx={{
                      width: "100%",
                      display: "flex",
                      alignItems: "center",
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "8px",
                      padding: "16px",
                      height: "430px",
                    }}
                  >
                    {compareRadarProps && (
                      <RedarChart
                        data={compareRadarProps.data}
                        graphLabels={compareRadarProps.graphLabels}
                      />
                    )}
                    <Box
                      sx={{
                        padding: 2,
                        borderRadius: "4px",
                        display: "flex",
                        flexDirection: "column",
                        gap: 2.5,
                        border: "2px solid",
                        borderColor: "action.hover",
                        height: "100%",
                        width: "400px",
                        overflowY: "auto",
                      }}
                    >
                      {Object.values(redarChart).map((item, idx) => {
                        return (
                          <Box
                            key={idx}
                            sx={{
                              display: "flex",
                              flexDirection: "column",
                              gap: 0.5,
                            }}
                          >
                            <Typography
                              typography={"s1"}
                              fontWeight={"fontWeightMedium"}
                              color="text.primary"
                            >
                              {item?.[0]?.name}
                            </Typography>
                            {item?.map((temp, index) => {
                              return (
                                <Box
                                  key={`${idx}-${index}`}
                                  display="flex"
                                  justifyContent="space-between"
                                >
                                  <Typography
                                    typography={"s2"}
                                    fontWeight={"fontWeightRegular"}
                                    color="text.primary"
                                    display="flex"
                                    gap={1}
                                  >
                                    <CompareDatasetSummaryIcon
                                      index={temp.datasetIndex}
                                    />
                                    {temp.name}
                                  </Typography>
                                  <Typography
                                    typography={"s2"}
                                    fontWeight={"fontWeightRegular"}
                                    color="text.primary"
                                  >
                                    {temp.average}%
                                  </Typography>
                                </Box>
                              );
                            })}
                          </Box>
                        );
                      })}
                    </Box>
                  </Box>
                </Box>
              )}
            </ShowComponent>
            <ShowComponent condition={!isCompare}>
              {redarChart?.label?.length > 0 && (
                <Box display={"flex"} gap={2} flexWrap={"wrap"}>
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "8px",
                      padding: "16px",
                      height: "430px",
                      width: "100%",
                    }}
                  >
                    <ShowComponent
                      condition={
                        redarChart?.label?.length > 0 &&
                        redarChart?.label?.length < 3
                      }
                    >
                      <Box width={500}>
                        <ColumnBarChart
                          data={redarChart.data}
                          graphLabels={redarChart.label}
                        />
                      </Box>
                    </ShowComponent>
                    <ShowComponent condition={redarChart?.label?.length >= 3}>
                      <RedarChart
                        data={redarChart.data}
                        graphLabels={redarChart.label}
                      />
                    </ShowComponent>
                    <Box
                      sx={{
                        ml: 4,
                        padding: 2,
                        borderRadius: "4px",
                        display: "flex",
                        flexDirection: "column",
                        gap: 2,
                        border: "1px solid",
                        borderColor: "action.hover",
                        height: "100%",
                        width: "250px",
                        overflowY: "auto",
                      }}
                    >
                      {redarChart.data.map((temp, ind) =>
                        redarChart.label.map((item, index) => (
                          <Box
                            key={`${ind}-${index}`}
                            sx={{
                              display: "flex",
                              alignItems: "center",
                              gap: 2,
                            }}
                          >
                            <Box
                              sx={{
                                backgroundColor: "status.success.bg",
                                padding: 1,
                                color: "status.success.fg",
                                display: "flex",
                                justifyContent: "center",
                                alignItems: "center",
                                width: "32px",
                                height: "32px",
                                borderRadius: "4px",
                              }}
                            >
                              <Iconify
                                // @ts-ignore
                                icon="qlementine-icons:success-16"
                                color="status.success.fg"
                              />
                            </Box>
                            <Box>
                              <Typography
                                typography="s3"
                                fontWeight={"fontWeightMedium"}
                                sx={{ color: "text.disabled", fontWeight: 500 }}
                              >
                                {item}
                              </Typography>
                              <Typography
                                typography="s1"
                                fontWeight={"fontWeightSemiBold"}
                                sx={{
                                  color: "text.primary",
                                  fontWeight: 600,
                                  fontSize: "1rem",
                                }}
                              >
                                {temp?.value?.[index] || 0} %
                              </Typography>
                            </Box>
                          </Box>
                        )),
                      )}
                    </Box>
                  </Box>
                </Box>
              )}
            </ShowComponent>

            <Box display={"flex"} gap={2} flexWrap={"wrap"}>
              {graphData?.map((item) => {
                if (item?.result.length === 0) return <></>;
                const headerData = {
                  name: item.name,
                  average:
                    item.output_type == "choices"
                      ? item.totalChoicesAvg
                      : item.output_type == "Pass/Fail"
                        ? item.totalPassRate || 0
                        : item.totalAvg || 0,
                  isNumericEval:
                    item.output_type == OutputTypes.NUMERIC
                      ? true
                      : item?.is_numeric_eval,
                  isNumericEvalPercentage: item?.is_numeric_eval_percentage,
                };
                const applySort = Boolean(item?.is_numeric_eval);
                const { graphLabels, graphData } =
                  item.output_type == "Pass/Fail"
                    ? getPassFailChartData(item?.result)
                    : getChartData(item?.result, applySort);

                return (
                  <Box
                    key={item.id}
                    sx={{
                      width: "calc(50% - 8px)",
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "8px",
                      padding: "16px",
                    }}
                  >
                    <ShowComponent condition={item.output_type == "choices"}>
                      <DonutChart
                        height={300}
                        data={graphData}
                        graphLabels={graphLabels}
                        headerData={headerData}
                        datasetIndex={selectedIndex}
                      />
                    </ShowComponent>
                    <ShowComponent condition={item.output_type == "Pass/Fail"}>
                      <StackBarChart
                        height={300}
                        data={graphData}
                        graphLabels={graphLabels}
                        headerData={headerData}
                        datasetIndex={selectedIndex}
                      />
                    </ShowComponent>
                    <ShowComponent condition={item.output_type == "score"}>
                      <AreaChartWrapper
                        data={graphData}
                        graphLabels={graphLabels}
                        headerData={headerData}
                        datasetIndex={selectedIndex}
                      />
                    </ShowComponent>
                  </Box>
                );
              })}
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
                  ? "No evaluation results to compare"
                  : "No evaluation results for this execution"}
              </Typography>
              <Typography
                typography={"s3"}
                fontWeight={"fontWeightRegular"}
                color="status.info.fg"
              >
                {isCompare
                  ? "Run an evaluation on these executions to compare their scores here."
                  : "Run an evaluation on it to see its scores here."}
              </Typography>
            </Box>
          </ShowComponent>
        </Box>
      </Suspense>
    </Box>
  );
};

TestAnalyticsEvalsCard.propTypes = {
  selectedIndex: PropTypes.number,
};

TestAnalyticsEvalsCard.defaultProps = {
  selectedIndex: -1,
};

export default TestAnalyticsEvalsCard;
