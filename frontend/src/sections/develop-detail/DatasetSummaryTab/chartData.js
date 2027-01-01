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

/**
 * compare-stats answers {dataset id: [get_eval_stats entry]} in snake_case.
 * This gives the comparison the names it reads.
 */
export const readCompareEvalStats = (result) =>
  Object.fromEntries(
    Object.entries(result ?? {}).map(([datasetId, items]) => [
      datasetId,
      (items ?? []).filter(Boolean).map((item) => ({
        ...item,
        outputType: item.output_type,
        totalAvg: item.total_avg,
        totalPassRate: item.total_pass_rate,
        totalChoicesAvg: item.total_choices_avg,
        isNumericEval: item.is_numeric_eval,
        isNumericEvalPercentage: item.is_numeric_eval_percentage,
      })),
    ]),
  );

/** compare-stats of prompts: {dataset id: get_prompt_stats answer}. */
export const readComparePromptStats = (result) =>
  Object.fromEntries(
    Object.entries(result ?? {}).map(([datasetId, stats]) => [
      datasetId,
      {
        ...stats,
        avgTokens: stats?.avg_tokens,
        avgCost: stats?.avg_cost,
        avgTime: stats?.avg_time,
      },
    ]),
  );

/** An evaluation's total: its choice shares, pass rate or average score. */
export const getEvalTotal = (item) => {
  if (item.output_type === "choices") return item.total_choices_avg;
  if (item.output_type === "Pass/Fail") return item.total_pass_rate;
  return item.total_avg;
};

/**
 * One entry per evaluation, with the results of every compared dataset.
 * `average` is the mean of the datasets' totals; for choices it is each
 * choice's shares in all datasets added up, of which the card names the
 * largest. The camelCase total of the evaluation's kind is the same value. The
 * `total_*` fields stay the first dataset's.
 */
export const generateCompareEvalData = (data) => {
  const mergedMap = {};
  const totalsMap = {};
  // {eval id: {choice: its shares in all datasets added up}}
  const sharesMap = {};

  Object.entries(data)?.forEach(([datasetId, items], datasetIndex) => {
    items?.forEach((item) => {
      const { id } = item;
      const result = (item.result ?? []).map((r) => ({
        datasetId,
        datasetIndex,
        ...r,
      }));

      if (!mergedMap[id]) {
        mergedMap[id] = { ...item, result };
        totalsMap[id] = [];
      } else {
        mergedMap[id].result.push(...result);
      }

      if (item.output_type === "choices") {
        Object.entries(item.total_choices_avg ?? {}).forEach(
          ([choice, share]) => {
            sharesMap[id] = sharesMap[id] ?? {};
            sharesMap[id][choice] =
              (sharesMap[id][choice] ?? 0) + Number(share);
          },
        );
        return;
      }
      const total = toFiniteNumber(getEvalTotal(item));
      if (total !== null) totalsMap[id].push(total);
    });
  });

  return Object.values(mergedMap).map((item) => {
    if (item.output_type === "choices") {
      // item is the first one's entry: null choices there say nothing of the
      // rest.
      const shares = sharesMap[item.id] ?? item.total_choices_avg ?? null;
      return { ...item, average: shares, totalChoicesAvg: shares };
    }
    const totals = totalsMap[item.id];
    const mean = totals.reduce((sum, v) => sum + v, 0) / totals.length;
    const average = totals.length ? Number(mean.toFixed(2)) : null;
    return {
      ...item,
      average,
      [item.output_type === "Pass/Fail" ? "totalPassRate" : "totalAvg"]:
        average,
    };
  });
};

export const generateComparePromptData = (data, selectedDatasets = []) => {
  const headerData = [];
  const graphData = [];
  Object.entries(data)?.forEach(([datasetId, items], datasetIndex) => {
    const { avg_tokens, avg_cost, avg_time, prompts } = items;
    headerData.push({
      avg_tokens,
      avg_cost,
      avg_time,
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
