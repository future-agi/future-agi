import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Tab, Typography } from "@mui/material";
import { ShowComponent } from "src/components/show";
import {
  getChartData,
  getPassFailChartData,
  summarizePassFailEval,
} from "../chartData";
import Iconify from "src/components/iconify";
import EvalsCardLoading from "../Loaders/EvalsCardLoading";
import CriticalIssues from "../CriticalIssues";
import { getSuffixForCharts } from "../ChartsContainer/constant";
import { OutputTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

// Eagerly load chart components — always visible on summary page
import RedarChart from "../ChartsContainer/RedarChart";
import AreaChartWrapper from "../ChartsContainer/AreaChartWrapper";
import StackBarChart from "../ChartsContainer/StackBarChart";
import DonutChart from "../ChartsContainer/DonutChart";
import ColumnBarChart from "../ChartsContainer/ColumnBarChart";
import AnalysisCard from "src/sections/common/Analysis/AnalysisCard";
import { datasetGridHref } from "src/sections/common/Analysis/analysisLinks";
import { SegmentedTabs } from "src/components/tabs/tabs";
import EvalsOverviewTable from "../EvalsOverviewTable";
import { useDsEvalsLayout } from "../dsEvalsLayout";
import ColumnsMenu from "src/sections/common/ux/oneview/ColumnsMenu";
import EvalHistogramCard, { FailingRowsLink } from "./EvalHistogramCard";

const EvalsCardGraphs = ({
  data,
  isPending,
  isLoading,
  datasetIndex,
  emptyComponent,
  showCriticalIssues = true,
  mode = "develop",
  overviewRows,
  agreement,
  datasetId,
  version,
}) => {
  const [view, setView] = useState("table");
  // A1-37: the evals table's columns (`3 hidden` by default), per dataset.
  const evalsLayout = useDsEvalsLayout(datasetId);
  const redarChart = useMemo(() => {
    const redarLabel = [];
    const redarData = [];
    const radarOutputType = [];
    const radarItems = [];
    const passFailSummary = [];

    data?.forEach((item) => {
      if (mode === "develop" && !item?.isVisible) return;
      if (
        item.output_type === "score" ||
        item.output_type === OutputTypes.NUMERIC
      ) {
        redarData.push(item.total_avg);
        redarLabel.push(item.name);
        radarOutputType.push(item.output_type);
        radarItems.push(item);
        passFailSummary.push(null);
      } else if (item.output_type === "Pass/Fail") {
        const summary = summarizePassFailEval(item);
        redarLabel.push(item.name);
        redarData.push(summary.average);
        radarOutputType.push(item.output_type);
        radarItems.push(item);
        passFailSummary.push(summary);
      }
    });

    if (redarLabel.length < 3) {
      return {
        label: redarLabel,
        items: radarItems,
        passFailSummary,
        data: redarLabel.map((item, index) => ({
          name: item,
          value: redarData.map((temp, ind) => (ind === index ? temp : null)),
          outputType: radarOutputType[index],
        })),
      };
    }

    return {
      label: redarLabel,
      items: radarItems,
      passFailSummary,
      data: [
        { value: redarData, name: redarLabel, outputType: radarOutputType },
      ],
    };
  }, [data, mode]);

  const hasOverview = Boolean(overviewRows?.length);
  const sideBySide = showCriticalIssues && !hasOverview;
  const rowByTemplate = useMemo(() => {
    const map = {};
    (overviewRows ?? []).forEach((r) => {
      if (!map[r.templateId]) map[r.templateId] = r;
    });
    return map;
  }, [overviewRows]);
  const evalLinks = useMemo(() => {
    const map = {};
    (overviewRows ?? []).forEach((r) => {
      map[r.id] = {
        count: r.failing ?? 0,
        // Without a filter the link would open every row.
        href: r.failingFilters?.length
          ? datasetGridHref(datasetId, r.failingFilters, { version })
          : null,
      };
    });
    return map;
  }, [overviewRows, datasetId, version]);

  if (isPending || isLoading) {
    return <EvalsCardLoading />;
  }

  const radarBox = (
    <ShowComponent condition={redarChart?.label?.length > 0}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          padding: "16px",
          height: "430px",
          bgcolor: "background.paper",
          ...(sideBySide ? {} : { width: "100%" }),
        }}
      >
        <ShowComponent
          condition={
            redarChart?.label?.length > 0 && redarChart?.label?.length < 3
          }
        >
          <Box width={sideBySide ? 500 : "calc(100% - 250px - 32px)"}>
            <ColumnBarChart
              data={redarChart.data}
              graphLabels={redarChart.label}
            />
          </Box>
        </ShowComponent>
        <ShowComponent condition={redarChart?.label?.length >= 3}>
          <Box
            sx={{
              width: sideBySide ? "auto" : "calc(100% - 250px - 32px)",
            }}
          >
            <RedarChart data={redarChart.data} graphLabels={redarChart.label} />
          </Box>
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
            width: sideBySide ? "250px" : "300px",
            overflowY: "auto",
          }}
        >
          {redarChart.label.map((temp, ind) => (
            <Box
              key={redarChart.items?.[ind]?.id ?? `${temp}-${ind}`}
              sx={{ display: "flex", alignItems: "center", gap: 2 }}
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
                  sx={{ color: "text.secondary", fontWeight: 500 }}
                >
                  {temp}
                </Typography>
                {(() => {
                  const pf = redarChart.passFailSummary?.[ind];
                  const rawValue =
                    redarChart?.label?.length > 0 &&
                    redarChart?.label?.length < 3
                      ? redarChart?.data?.[ind]?.value?.[ind]
                      : redarChart?.data?.[0]?.value?.[ind];
                  const isUnknown = pf && (pf.isEmpty || pf.average == null);
                  const displayValue = isUnknown
                    ? "Unknown"
                    : `${rawValue ?? 0} ${getSuffixForCharts(redarChart.items, ind)}`.trim();
                  const breakdownParts = [];
                  if (pf && (pf.errorCount > 0 || pf.errorRate > 0)) {
                    breakdownParts.push(
                      `Error: ${pf.errorRate}%${pf.errorCount > 0 ? ` (${pf.errorCount})` : ""}`,
                    );
                  }
                  if (pf && (pf.unknownCount > 0 || pf.unknownRate > 0)) {
                    breakdownParts.push(
                      `Unknown: ${pf.unknownRate}%${pf.unknownCount > 0 ? ` (${pf.unknownCount})` : ""}`,
                    );
                  }
                  return (
                    <>
                      <Typography
                        typography="s1"
                        fontWeight="fontWeightSemiBold"
                        color={isUnknown ? "text.secondary" : "text.primary"}
                        data-testid={`radar-eval-summary-${ind}`}
                      >
                        {displayValue}
                      </Typography>
                      {breakdownParts.length > 0 && (
                        <Typography
                          typography="s3"
                          color="text.secondary"
                          data-testid={`radar-eval-breakdown-${ind}`}
                        >
                          {breakdownParts.join(" · ")}
                        </Typography>
                      )}
                    </>
                  );
                })()}
              </Box>
            </Box>
          ))}
        </Box>
      </Box>
    </ShowComponent>
  );
  return (
    <Box display={"flex"} gap={2} flexDirection={"column"} height="97%">
      <ShowComponent condition={data?.length > 0}>
        {hasOverview ? (
          <>
            <AnalysisCard
              icon="solar:clipboard-check-linear"
              title="Evals on this dataset"
              subtitle={`${overviewRows.length} ${overviewRows.length === 1 ? "eval" : "evals"} · pass rates use each eval's direction and threshold`}
              actions={
                <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                  {view === "table" && <ColumnsMenu layout={evalsLayout} />}
                  <Box sx={{ mb: 0 }}>
                    <SegmentedTabs value={view} onChange={(e, v) => setView(v)}>
                      <Tab label="Table" value="table" />
                      <Tab label="Radar" value="radar" />
                    </SegmentedTabs>
                  </Box>
                </Box>
              }
            >
              {view === "table" ? (
                <EvalsOverviewTable
                  rows={overviewRows}
                  agreement={agreement}
                  datasetId={datasetId}
                  version={version}
                />
              ) : (
                radarBox
              )}
            </AnalysisCard>
            <Box display={"flex"} gap={2}>
              <ShowComponent condition={showCriticalIssues}>
                <Box
                  sx={{
                    flex: 1,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "8px",
                    height: "430px",
                  }}
                >
                  <CriticalIssues mode={mode} evalLinks={evalLinks} />
                </Box>
              </ShowComponent>
            </Box>
          </>
        ) : (
          <Box display={"flex"} gap={2} flexWrap={"wrap"}>
            {radarBox}
            <ShowComponent condition={showCriticalIssues}>
              <Box
                sx={{
                  flex: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  height: "430px",
                }}
              >
                <CriticalIssues mode={mode} evalLinks={evalLinks} />
              </Box>
            </ShowComponent>
          </Box>
        )}

        <Box display={"flex"} gap={2} flexWrap={"wrap"}>
          {data
            ?.filter((e) => (mode === "develop" ? e?.isVisible : true))
            ?.map((item) => {
              const passFailSummary =
                item.output_type == "Pass/Fail"
                  ? summarizePassFailEval(item)
                  : null;
              const headerData = {
                name: item.name,
                average:
                  item.output_type == "choices"
                    ? item.total_choices_avg
                    : item.output_type == "Pass/Fail"
                      ? passFailSummary.average
                      : item.total_avg,
                ...(passFailSummary
                  ? {
                      errorRate: passFailSummary.errorRate,
                      unknownRate: passFailSummary.unknownRate,
                      errorCount: passFailSummary.errorCount,
                      unknownCount: passFailSummary.unknownCount,
                      passCount: passFailSummary.passCount,
                      failCount: passFailSummary.failCount,
                      totalCells: passFailSummary.totalCells,
                      status: passFailSummary.status,
                      isEmpty: passFailSummary.isEmpty,
                    }
                  : {}),
                isNumericEval:
                  item.output_type == OutputTypes.NUMERIC
                    ? true
                    : item?.is_numeric_eval,
                isNumericEvalPercentage: item?.is_numeric_eval_percentage,
              };
              const applySort = Boolean(item?.is_numeric_eval);
              const overviewRow = rowByTemplate[item.id];
              // eval-stats sends a score eval's percentiles, not a histogram:
              // without bins the percentile chart below shows them.
              const hasHistogram = Boolean(overviewRow?.histogram?.length);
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
                    bgcolor: "background.paper",
                  }}
                >
                  <ShowComponent condition={item.output_type == "choices"}>
                    <DonutChart
                      height={300}
                      data={graphData}
                      graphLabels={graphLabels}
                      headerData={headerData}
                      datasetIndex={datasetIndex}
                    />
                  </ShowComponent>
                  <ShowComponent condition={item.output_type == "Pass/Fail"}>
                    <StackBarChart
                      height={350}
                      data={graphData}
                      graphLabels={graphLabels}
                      headerData={headerData}
                      datasetIndex={datasetIndex}
                    />
                    {overviewRow && (
                      <FailingRowsLink
                        row={overviewRow}
                        datasetId={datasetId}
                        version={version}
                      />
                    )}
                  </ShowComponent>
                  <ShowComponent
                    condition={item.output_type == "score" && hasHistogram}
                  >
                    {hasHistogram && (
                      <EvalHistogramCard
                        row={overviewRow}
                        datasetId={datasetId}
                        version={version}
                      />
                    )}
                  </ShowComponent>
                  <ShowComponent
                    condition={
                      (item.output_type == "score" && !hasHistogram) ||
                      item.output_type === OutputTypes.NUMERIC
                    }
                  >
                    <AreaChartWrapper
                      data={graphData}
                      graphLabels={graphLabels}
                      headerData={headerData}
                      datasetIndex={datasetIndex}
                    />
                  </ShowComponent>
                </Box>
              );
            })}
        </Box>
      </ShowComponent>
      <ShowComponent condition={!data || data?.length === 0}>
        {emptyComponent}
      </ShowComponent>
    </Box>
  );
};

EvalsCardGraphs.propTypes = {
  data: PropTypes.array,
  isPending: PropTypes.bool,
  isLoading: PropTypes.bool,
  datasetIndex: PropTypes.number,
  emptyComponent: PropTypes.any,
  showCriticalIssues: PropTypes.bool,
  mode: PropTypes.string,
  overviewRows: PropTypes.array,
  agreement: PropTypes.array,
  datasetId: PropTypes.string,
  version: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};

export default EvalsCardGraphs;
