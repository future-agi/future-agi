import AnnotationHeaderCellRenderer from "./AnnotationHeaderCellRenderer";
import NewAnnotationCellRenderer from "../NewAnnotationCellRenderer";

export const generateAnnotationColumnsFromConfig = (
  items = [],
  expandedMetrics = [],
) => {
  if (!items.length) {
    return [];
  }

  const grouping = {};
  for (const eachCol of items) {
    if (!grouping[eachCol?.group_by]) {
      grouping[eachCol?.group_by] = [eachCol];
    } else {
      grouping[eachCol?.group_by].push(eachCol);
    }
  }

  return Object.values(grouping).flatMap((metrics) =>
    metrics.flatMap((metric) => {
      const metricId = metric?.id;
      const displayName = metric?.name?.replace(/_/g, " ") || metricId;
      const outputType = metric?.annotation_label_type;
      const settings = metric?.settings || {};
      const answerCount = (data) => data?.annotation_outputs?.[metricId]?.count;
      const isExpanded =
        outputType === "text" || expandedMetrics.includes(metricId);

      if (!isExpanded) {
        return {
          headerName: displayName,
          field: `annotation_outputs.${metricId}`,
          flex: 1,
          minWidth: 200,
          headerComponent: AnnotationHeaderCellRenderer,
          headerComponentParams: {
            displayName: displayName,
            metricId,
            isTextType: outputType === "text",
            showActions: true,
          },
          valueGetter: (params) => {
            const metricData = params?.data?.annotation_outputs?.[metricId];
            if (!metricData) return null;
            if (metricData.score !== undefined) return metricData.score;
            const { annotators: _, ...aggregates } = metricData;
            return Object.keys(aggregates)?.length > 0 ? aggregates : null;
          },
          cellRenderer: NewAnnotationCellRenderer,
          cellRendererParams: {
            annotationType: outputType,
            isAverage: true,
            answerCount,
            settings,
          },
        };
      }

      // Expanded columns stay flat so AG Grid does not create a tall global
      // grouped-header row that makes unrelated columns look oversized.
      const metricAnnotators = Object.values(metric?.annotators || {});

      const avgColumn = {
        headerName: "Avg",
        field: `annotation_outputs.${metricId}.score`,
        flex: 1,
        minWidth: 200,
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: false,
          subLabel: "Avg",
          subLabelType: "average",
          showActions: true,
        },
        valueGetter: (params) => {
          const metricData = params?.data?.annotation_outputs?.[metricId];
          if (!metricData) return null;
          if (metricData?.score !== undefined) return metricData?.score;
          const { annotators: _, ...aggregates } = metricData;
          return Object.keys(aggregates)?.length > 0 ? aggregates : null;
        },
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: true,
          answerCount,
          settings,
        },
      };

      const annotatorColumns = metricAnnotators.map((annotator) => ({
        headerName: annotator?.user_name,
        field: `annotation_outputs.${metricId}.annotators.${annotator?.user_id}`,
        flex: 1,
        minWidth: 200,
        ...(outputType === "text" ? { wrapText: true, autoHeight: true } : {}),
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: outputType === "text",
          subLabel: annotator?.user_name,
          subLabelType: "person",
          showActions: outputType === "text",
        },
        valueGetter: (params) => {
          const annotatorData =
            params?.data?.annotation_outputs?.[metricId]?.annotators?.[
              annotator.user_id
            ];
          if (!annotatorData) return null;
          if (annotatorData?.score !== undefined) return annotatorData?.score;

          return annotatorData.value ?? null;
        },
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: false,
          settings,
        },
      }));

      return [
        ...(outputType !== "text" ? [avgColumn] : []),
        ...annotatorColumns,
      ];
    }),
  );
};
