import { Box, Button, Checkbox, Typography, useTheme } from "@mui/material";
import { chartAxisColors } from "src/theme/data-colors";
import { escapedTooltip } from "src/components/charts/chartTextOptions";
import React, { useEffect, useMemo, useRef, useState } from "react";
import ReactApexChart from "react-apexcharts";
import PropTypes from "prop-types";
import { generateAllColors } from "src/sections/projects/ChartsView/common";
import { palette } from "src/theme/palette";
import CompareDatasetSummaryIcon from "../CompareDatasetSummaryIcon";
import TotalRowCount from "./TotalRowCount";

const getDefaultOptions = (isDark, axis) => ({
  chart: {
    height: 350,
    type: "bar",
    stacked: true,
    background: "transparent",
    zoom: { type: "x", enabled: true, autoScaleYaxis: true },
    selection: {
      enabled: true,
      type: "x",
    },
    toolbar: {
      show: false,
    },
    foreColor: axis.foreColor,
  },
  theme: { mode: isDark ? "dark" : "light" },
  tooltip: {
    theme: isDark ? "dark" : "light",
    x: escapedTooltip.x,
    y: { title: escapedTooltip.y.title },
  },
  grid: {
    show: true,
    strokeDashArray: 10,
    borderColor: axis.gridColor,
  },
  dataLabels: {
    enabled: false,
  },
  stroke: {
    curve: "smooth",
  },
  yaxis: {
    show: true,
    autoScale: true,
  },
  xaxis: {
    categories: [],
  },
  legend: {
    show: true,
    onItemClick: {
      toggleDataSeries: false,
    },
  },
  plotOptions: {
    bar: {
      columnWidth: "16px",
    },
  },
  colors: generateAllColors(palette, ["green", "red", "orange", "grey"]),
});

const StackBarChart = ({
  data,
  graphLabels,
  headerData,
  datasetIndex,
  height = 250,
}) => {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const defaultOptions = useMemo(
    () => getDefaultOptions(isDark, chartAxisColors(theme)),
    [isDark, theme],
  );
  const chartRef = useRef(null);
  const containerRef = useRef(null);
  const [visibleSeries, setVisibleSeries] = useState(() =>
    (data || []).map((item) => ({
      ...item,
      active: true,
      value: { data: item.value, name: item.name },
    })),
  );
  const [containerHeight, setContainerHeight] = useState(0);

  useEffect(() => {
    if (visibleSeries.length > 1 && containerRef.current) {
      setContainerHeight(containerRef.current.offsetHeight + 20);
    }
  }, [visibleSeries.length]);

  useEffect(() => {
    const newData = data?.map((item) => ({
      ...item,
      active: true,
      value: { data: item.value, name: item.name },
    }));
    setVisibleSeries(newData || []);
  }, [data]);

  const series = useMemo(() => {
    const pass = [];
    const fail = [];
    const error = [];
    const unknown = [];
    visibleSeries.forEach((item) => {
      if (item.active) {
        pass.push(item.value.data[0] ?? 0);
        fail.push(item.value.data[1] ?? 0);
        error.push(item.value.data[2] ?? 0);
        unknown.push(item.value.data[3] ?? 0);
      } else {
        pass.push(0);
        fail.push(0);
        error.push(0);
        unknown.push(0);
      }
    });

    return [
      { name: "Pass", data: pass },
      { name: "Fail", data: fail },
      { name: "Error", data: error },
      { name: "Unknown", data: unknown },
    ];
  }, [visibleSeries]);

  const clickAllLegend = (active) => {
    setVisibleSeries((pre) =>
      pre.map((item) => ({
        ...item,
        active: !active,
      })),
    );
  };

  const handleLegendClick = (allActive, index) => {
    const current = [
      ...visibleSeries.map((temp, ind) =>
        ind === index
          ? { ...temp, active: allActive ? true : !temp.active }
          : { ...temp, active: allActive ? false : temp.active },
      ),
    ];
    setVisibleSeries(current);
  };

  const CustomLegend = () => {
    const notAllSelected =
      visibleSeries.length === 1
        ? true
        : visibleSeries.some((item) => !item.active);
    if (visibleSeries?.length === 0) return <></>;
    return (
      <Box
        display="flex"
        flexWrap={"wrap"}
        sx={{ gap: "8px 16px" }}
        ref={containerRef}
      >
        {visibleSeries.length > 1 && (
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            aria-pressed={!notAllSelected}
            onClick={() => clickAllLegend(!notAllSelected)}
            sx={{
              borderColor: !notAllSelected ? "text.primary" : "divider",
              bgcolor: !notAllSelected ? "action.selected" : "transparent",
              color: !notAllSelected ? "text.primary" : "text.secondary",
            }}
          >
            All
          </Button>
        )}
        {visibleSeries.map((item, index) => {
          const isActive = notAllSelected && item.active;
          const currentIndex =
            datasetIndex || datasetIndex === 0
              ? datasetIndex
              : item.datasetIndex;
          if (visibleSeries.length === 1) return null;
          return (
            <Box
              key={index}
              display={"flex"}
              alignItems="center"
              gap={0.5}
              color={"text.primary"}
              sx={{ cursor: "pointer" }}
              border={"1px solid"}
              borderColor={"divider"}
              paddingX={"12px"}
              borderRadius={"4px"}
              onClick={() => handleLegendClick(!notAllSelected, index)}
            >
              <Checkbox sx={{ padding: 0 }} checked={isActive} />
              <CompareDatasetSummaryIcon index={currentIndex} />
              <Typography typography={"s1"} fontWeight={"fontWeightMedium"}>
                {item.name}
              </Typography>
              <TotalRowCount value={item.total_cells} />
            </Box>
          );
        })}
      </Box>
    );
  };

  const errorRate = headerData?.errorRate ?? 0;
  const unknownRate = headerData?.unknownRate ?? 0;
  const errorCount = headerData?.errorCount ?? 0;
  const unknownCount = headerData?.unknownCount ?? 0;
  const isEmptyUnknown =
    headerData?.isEmpty === true ||
    !(data?.length > 0) ||
    (headerData?.average == null &&
      (headerData?.status === "unknown" || headerData?.totalCells === 0));
  const hasErrorBreakdown = errorCount > 0 || errorRate > 0;
  const hasUnknownBreakdown = unknownCount > 0 || unknownRate > 0;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        justifyContent: "space-between",
        height: "100%",
      }}
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Box display="flex" flexWrap="wrap" alignItems="center" gap={0.75}>
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            {headerData?.name} :
          </Typography>
          {isEmptyUnknown || headerData?.average == null ? (
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              color="text.secondary"
              data-testid="eval-header-average"
            >
              Unknown
            </Typography>
          ) : (
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              color="status.success.fg"
              data-testid="eval-header-average"
            >
              {headerData.average}%
            </Typography>
          )}
          {visibleSeries?.length === 1 && (
            <TotalRowCount value={visibleSeries?.[0]?.total_cells} />
          )}
          {hasErrorBreakdown && (
            <Typography
              typography="s3"
              fontWeight="fontWeightMedium"
              color="status.danger.fg"
              data-testid="eval-header-error"
            >
              {`Error: ${errorRate}%${errorCount > 0 ? ` (${errorCount})` : ""}`}
            </Typography>
          )}
          {hasUnknownBreakdown && (
            <Typography
              typography="s3"
              fontWeight="fontWeightMedium"
              color="text.secondary"
              data-testid="eval-header-unknown"
            >
              {`Unknown: ${unknownRate}%${unknownCount > 0 ? ` (${unknownCount})` : ""}`}
            </Typography>
          )}
        </Box>
        <CustomLegend />
      </Box>
      {isEmptyUnknown ? (
        <Box
          data-testid="pass-fail-unknown-state"
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            minHeight: Math.max(120, height - containerHeight),
            borderRadius: 1,
            bgcolor: "background.neutral",
            px: 2,
          }}
        >
          <Typography typography="s2" color="text.secondary">
            Unknown — no scored cells available
          </Typography>
        </Box>
      ) : (
        <ReactApexChart
          ref={chartRef}
          // @ts-ignore
          options={{
            ...defaultOptions,
            xaxis: {
              categories: graphLabels,
              labels: {
                trim: true,
                rotate: 0,
                rotateAlways: false,
                hideOverlappingLabels: false,
              },
            },
          }}
          series={series}
          type="bar"
          height={height - containerHeight}
        />
      )}
    </Box>
  );
};

export default StackBarChart;

StackBarChart.propTypes = {
  data: PropTypes.array,
  graphLabels: PropTypes.array,
  headerData: PropTypes.object,
  datasetIndex: PropTypes.number,
  height: PropTypes.number,
};
