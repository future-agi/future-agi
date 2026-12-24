import { cleanChoiceLabel } from "../DataTab/common";

export const getChartData = (values, applySort = false) => {
  const graphLabels = [];
  const graphData = [];
  values?.forEach((item) => {
    // Replace null values with 0
    let finalOutput = Object.fromEntries(
      Object.entries(item?.output || {}).map(([key, value]) => [
        key,
        value == null ? 0 : value,
      ]),
    );
    let finalValue = Object.values(finalOutput);
    let finalLabels = Object.keys(finalOutput).map(cleanChoiceLabel);

    if (applySort) {
      const sortedObject = Object.fromEntries(
        Object.entries(item?.output)
          .sort(([a], [b]) => Number(a) - Number(b))
          .map(([k, v]) => [`_${k}`, v]), //convert keys to string to avoid numeric sorting issues when decimals are involved
      );
      finalOutput = sortedObject;

      finalValue = Object.values(sortedObject);
      finalLabels = Object.keys(sortedObject).map((k) =>
        cleanChoiceLabel(k.slice(1)),
      ); //remove the leading underscore
    }

    graphData.push({
      ...item,
      name: item.name || "",
      id: item.id,
      value: finalValue,
      output: finalOutput, // to retain original output structure
    });

    if (graphLabels.length === 0) {
      graphLabels.push(...finalLabels);
    }
  });
  return { graphLabels, graphData };
};

const toFiniteNumber = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
};

const resolvePassFailStatus = ({
  status,
  totalCells,
  errorCount,
  errorRate,
  unknownCount,
  unknownRate,
  passRate,
}) => {
  if (status === "error" || status === "unknown" || status === "ok") {
    return status;
  }
  if (errorCount > 0 || (errorRate ?? 0) > 0) {
    return "error";
  }
  if (
    totalCells === 0 ||
    unknownCount > 0 ||
    (unknownRate ?? 0) > 0 ||
    passRate == null
  ) {
    return "unknown";
  }
  return "ok";
};

export const summarizePassFailEval = (item) => {
  const results = Array.isArray(item?.result) ? item.result : [];
  const totals = results.reduce(
    (acc, entry) => {
      const output = entry?.output || {};
      acc.totalCells += toFiniteNumber(entry?.total_cells) ?? 0;
      acc.passCount += toFiniteNumber(output.pass_count) ?? 0;
      acc.failCount += toFiniteNumber(output.fail_count) ?? 0;
      acc.errorCount += toFiniteNumber(output.error_count) ?? 0;
      acc.unknownCount += toFiniteNumber(output.unknown_count) ?? 0;
      return acc;
    },
    {
      totalCells: 0,
      passCount: 0,
      failCount: 0,
      errorCount: 0,
      unknownCount: 0,
    },
  );

  const passRate = toFiniteNumber(item?.total_pass_rate);
  const failRate = toFiniteNumber(item?.total_fail_rate);
  const errorCount =
    toFiniteNumber(item?.total_error_count) ?? totals.errorCount;
  const unknownCount =
    toFiniteNumber(item?.total_unknown_count) ?? totals.unknownCount;
  const errorRate =
    toFiniteNumber(item?.total_error_rate) ??
    (totals.totalCells > 0 && errorCount > 0
      ? Number(((errorCount / totals.totalCells) * 100).toFixed(2))
      : 0);
  const unknownRate =
    toFiniteNumber(item?.total_unknown_rate) ??
    (totals.totalCells > 0 && unknownCount > 0
      ? Number(((unknownCount / totals.totalCells) * 100).toFixed(2))
      : 0);
  const isEmpty =
    results.length === 0 || (totals.totalCells === 0 && passRate == null);
  const status = resolvePassFailStatus({
    status: item?.status,
    totalCells: isEmpty ? 0 : totals.totalCells,
    errorCount,
    errorRate,
    unknownCount,
    unknownRate,
    passRate,
  });

  return {
    average: passRate,
    passRate,
    failRate,
    errorRate,
    unknownRate,
    passCount: totals.passCount,
    failCount: totals.failCount,
    errorCount,
    unknownCount,
    totalCells: totals.totalCells,
    status,
    isEmpty,
  };
};

export const getPassFailChartData = (values) => {
  const graphLabels = [];
  const graphData = [];

  values?.forEach((item) => {
    const output = item?.output || {};
    const error = toFiniteNumber(output.error) ?? 0;
    const unknown = toFiniteNumber(output.unknown) ?? 0;
    const passCount = toFiniteNumber(output.pass_count) ?? 0;
    const failCount = toFiniteNumber(output.fail_count) ?? 0;
    const errorCount = toFiniteNumber(output.error_count) ?? 0;
    const unknownCount = toFiniteNumber(output.unknown_count) ?? 0;
    const totalCells = toFiniteNumber(item?.total_cells) ?? 0;
    // The pass and fail rates are shares of the scored cells. The stack shows
    // shares of all cells, so its four parts add up to 100.
    const hasCounts = totalCells > 0 && passCount + failCount > 0;
    const pass = hasCounts
      ? Number(((passCount / totalCells) * 100).toFixed(2))
      : toFiniteNumber(output.pass) ?? 0;
    const fail = hasCounts
      ? Number(((failCount / totalCells) * 100).toFixed(2))
      : toFiniteNumber(output.fail) ?? 0;
    const status = resolvePassFailStatus({
      status: output.status,
      totalCells,
      errorCount,
      errorRate: error,
      unknownCount,
      unknownRate: unknown,
      passRate: toFiniteNumber(output.pass),
    });

    graphLabels.push(item.name);
    const newData = {
      ...item,
      name: item.name || "",
      id: item.id,
      value: [pass, fail, error, unknown],
      counts: {
        pass: passCount,
        fail: failCount,
        error: errorCount,
        unknown: unknownCount,
      },
      status,
    };
    graphData.push(newData);
  });
  return { graphLabels, graphData };
};

export const generateCompareEvalData = (data) => {
  const mergedMap = {};
  const avgMap = {};

  Object.entries(data)?.forEach(([datasetId, items], datasetIndex) => {
    items?.forEach((item) => {
      const { id, result, totalChoicesAvg, totalPassRate, totalAvg } = item;

      const average = totalPassRate ?? totalAvg ?? null;

      if (!mergedMap[id]) {
        avgMap[id] = totalChoicesAvg ? null : average !== null ? [average] : [];

        mergedMap[id] = {
          ...item,
          result: result?.map((r) => ({
            datasetId,
            datasetIndex,
            ...r,
          })),
        };
      } else {
        if (average !== null && !totalChoicesAvg) {
          avgMap[id]?.push(average);
        }

        mergedMap[id].result.push(
          ...result.map((r) => ({
            datasetId,
            datasetIndex,
            ...r,
          })),
        );
      }
    });
  });

  return Object.values(mergedMap).map((item) => {
    let averageValue = item.totalChoicesAvg;
    if (!item.totalChoicesAvg) {
      const arr = avgMap[item.id];
      averageValue = arr.length
        ? arr.reduce((sum, v) => sum + v, 0) / arr.length
        : null;
    }

    return {
      ...item,
      [item.outputType === "choices"
        ? "totalChoicesAvg"
        : item.outputType === "Pass/Fail"
          ? "totalPassRate"
          : "totalAvg"]: averageValue,
    };
  });
};

export const generateComparePromptData = (data, selectedDatasets = []) => {
  const headerData = [];
  const graphData = [];
  Object.entries(data)?.forEach(([datasetId, items], datasetIndex) => {
    const { avgTokens, avgCost, avgTime, prompts } = items;
    headerData.push({
      avgTokens,
      avgCost,
      avgTime,
      datasetIndex,
      datasetId,
      datasetName: selectedDatasets[datasetIndex],
    });
    prompts?.forEach((temp) => {
      graphData.push({
        datasetIndex: datasetIndex,
        datasetId: datasetId,
        name: temp.name,
        value: [
          temp.input_token ?? temp.inputToken,
          temp.output_token ?? temp.outputToken,
          temp.total_token ?? temp.totalToken,
        ],
      });
    });
  });
  return { headerData, graphData };
};
