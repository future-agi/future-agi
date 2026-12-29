/**
 * Radar series for the evaluations card.
 *
 * Compare mode returns, per template name, one entry per execution with the
 * template's total (score average or pass rate). Single-run mode returns the
 * labels and values of the selected execution's score and Pass/Fail templates.
 * A total is null when nothing was graded; the radar draws it as 0, as the
 * compare series and the card header do.
 */
export const buildRadarData = ({ data, graphData, isCompare }) => {
  const obj = {};
  if (isCompare) {
    Object.entries(data || {}).map(([id, item], index) => {
      item.forEach((temp) => {
        if (temp.output_type === "score") {
          if (!obj[temp.name]) {
            obj[temp.name] = [
              {
                datasetId: id,
                name: temp.name,
                datasetIndex: index,
                average: temp.total_avg || 0,
              },
            ];
          } else {
            obj[temp.name].push({
              datasetId: id,
              name: temp.name,
              datasetIndex: index,
              average: temp.total_avg || 0,
            });
          }
        }
        if (temp.output_type === "Pass/Fail") {
          if (!obj[temp.name]) {
            obj[temp.name] = [
              {
                datasetId: id,
                name: temp.name,
                datasetIndex: index,
                average: temp.total_pass_rate || 0,
              },
            ];
          } else {
            obj[temp.name].push({
              datasetId: id,
              name: temp.name,
              datasetIndex: index,
              average: temp.total_pass_rate || 0,
            });
          }
        }
      });
    });
  }
  if (!isCompare) {
    const redarLabel = [];
    const redarData = [];
    graphData?.forEach((item) => {
      if (item.output_type === "score") {
        redarData.push(item.total_avg ?? 0);
        redarLabel.push(item.name);
      }
      if (item.output_type === "Pass/Fail") {
        redarLabel.push(item.name);
        redarData.push(item.total_pass_rate ?? 0);
      }
    });

    return { label: redarLabel, data: [{ value: redarData }] };
  }

  return obj;
};
