import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import ReactApexChart from "react-apexcharts";

import { seriesColor } from "src/theme/data-colors";

import type { RlRun } from "../rlTypes";

const pct = (v: number | null) => (v == null ? "-" : `${Math.round(v * 100)}%`);

// Share of attempts that pass, by round, one line per run.
export default function RewardChart({ runs, height = 240 }: { runs: RlRun[]; height?: number }) {
  const theme = useTheme();
  const steps = Math.max(0, ...runs.map((r) => r.passByRound.length));
  const axis = { colors: theme.palette.text.secondary, fontSize: "12px" };
  return (
    <Box sx={{ mx: -1 }}>
      <ReactApexChart
        type="line"
        height={height}
        series={runs.map((r) => ({ name: r.name, data: r.passByRound.map((v) => (v == null ? null : Math.round(v * 100) / 100)) }))}
        options={{
          chart: {
            toolbar: { show: false },
            zoom: { enabled: false },
            animations: { enabled: false },
            fontFamily: theme.typography.fontFamily,
            background: "transparent",
            parentHeightOffset: 0,
          },
          theme: { mode: theme.palette.mode },
          colors: runs.map((_, i) => seriesColor(theme, i)),
          stroke: { width: 2, curve: "smooth" },
          legend: { show: runs.length > 1, position: "top", horizontalAlign: "left", fontSize: "12px", labels: { colors: theme.palette.text.secondary } },
          grid: { borderColor: theme.palette.divider, strokeDashArray: 4, xaxis: { lines: { show: false } } },
          xaxis: {
            categories: Array.from({ length: steps }, (_, i) => i + 1),
            title: { text: "Round", style: { color: theme.palette.text.secondary, fontSize: "11px", fontWeight: 400 } },
            tickAmount: Math.min(steps, 10),
            labels: { style: axis },
            axisBorder: { show: false },
            axisTicks: { show: false },
            tooltip: { enabled: false },
          },
          yaxis: { min: 0, max: 1, tickAmount: 4, labels: { style: axis, formatter: (v: number) => pct(v) } },
          tooltip: { shared: true, intersect: false, x: { formatter: (v: number) => `Round ${v}` }, y: { formatter: (v: number) => pct(v) } },
        }}
      />
    </Box>
  );
}

export function Sparkline({ values }: { values: (number | null)[] }) {
  const theme = useTheme();
  return (
    <ReactApexChart
      type="line"
      width={96}
      height={28}
      series={[{ name: "Share passing", data: values }]}
      options={{
        chart: { sparkline: { enabled: true }, animations: { enabled: false } },
        stroke: { width: 1.5, curve: "smooth" },
        colors: [seriesColor(theme, 0)],
        yaxis: { min: 0, max: 1 },
        tooltip: { enabled: false },
      }}
    />
  );
}
