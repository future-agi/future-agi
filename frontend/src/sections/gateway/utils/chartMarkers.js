// ApexCharts draws a line or area only between two neighbouring points, and no
// dot on a point by itself. A series with one bucket, or with traffic in
// buckets that have none on either side, then shows an empty plot. These
// options put a dot on exactly those points, so longer runs keep a clean line.

const DOT_SIZE = 4;

// A point as a chart series holds it: { x, y }, or the bare value of a
// category axis.
const isDrawn = (point) => {
  const y = point !== null && typeof point === "object" ? point.y : point;
  return y !== null && y !== undefined && Number.isFinite(Number(y));
};

/** ApexCharts `markers` for `series`; `colors` are the chart's own, by series. */
export function isolatedPointMarkers(series, colors, strokeColor) {
  const discrete = [];
  (series || []).forEach(({ data = [] }, seriesIndex) => {
    data.forEach((point, dataPointIndex) => {
      if (
        !isDrawn(point) ||
        isDrawn(data[dataPointIndex - 1]) ||
        isDrawn(data[dataPointIndex + 1])
      ) {
        return;
      }
      discrete.push({
        seriesIndex,
        dataPointIndex,
        fillColor: colors[seriesIndex % colors.length],
        strokeColor,
        size: DOT_SIZE,
      });
    });
  });
  return { size: 0, discrete };
}

/** Whether any point of the chart's series is above zero. */
export const hasPositivePoint = (series) =>
  (series || []).some(({ data = [] }) =>
    data.some((point) => isDrawn(point) && Number(point.y ?? point) > 0),
  );
