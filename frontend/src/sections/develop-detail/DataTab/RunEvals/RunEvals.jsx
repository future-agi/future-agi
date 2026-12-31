import React, { useEffect, useMemo, useState } from "react";
import {
  DialogContent,
  Skeleton,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useParams } from "react-router";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import PropTypes from "prop-types";
import { useAgThemeWithoutGridWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import { ROW_HEIGHT } from "src/theme/sizes";
import {
  conditionalConfigUsesCode,
  isCodeColumn,
} from "../../AddColumn/ExecuteCode/codeDisabled";
import { DynamicColumnOriginTypes } from "../common";
import {
  getColumnDependencyIds,
  getEvalDependencyIds,
} from "../dependentColumns";

const getOriginType = (item) => item?.originType ?? item?.origin_type;
const getSourceId = (item) => item?.sourceId ?? item?.source_id;

const isRunnableColumn = (item) => {
  const originType = getOriginType(item);
  return (
    originType === "run_prompt" || DynamicColumnOriginTypes.includes(originType)
  );
};

const usesCode = (item) =>
  isCodeColumn(item) ||
  (getOriginType(item) === "conditional" &&
    conditionalConfigUsesCode(item?.metadata?.config));

/** Why each of these columns can't run here, by column id. */
const readCodeRefusals = async (columnIds) => {
  const answers = await Promise.allSettled(
    columnIds.map((id) =>
      axios.get(endpoints.develop.addColumns.getColumnConfig(id)),
    ),
  );
  // Without an answer the column stays on offer; the server decides on Run.
  return Object.fromEntries(
    answers.map((answer, index) => [
      columnIds[index],
      answer.value?.data?.result?.rerun_refusal,
    ]),
  );
};

const RefusedColumn = ({ data }) => (
  <Stack sx={{ minWidth: 0 }} title={data.refusal}>
    <Typography typography="s2" color="text.disabled" noWrap>
      {data.content}
    </Typography>
    <Typography typography="s3" color="text.secondary" noWrap>
      {data.refusal}
    </Typography>
  </Stack>
);

RefusedColumn.propTypes = { data: PropTypes.object };

const RunEvals = ({ gridRef, setIsData }) => {
  const [mainData, setMainData] = useState(null);
  const { dataset } = useParams();
  const theme = useTheme();
  const agThemeWithoutGrid = useAgThemeWithoutGridWith(
    AG_THEME_OVERRIDES.withColumnBorder,
  );

  const { data: datasetUserEvalList, isLoading: isLoadingUserEvalList } =
    useQuery({
      queryFn: () =>
        axios.get(endpoints.develop.eval.getEvalsList(dataset), {
          params: {
            eval_type: "user",
          },
        }),
      queryKey: ["develop", "user-eval-list", dataset],
      select: (d) => d?.data?.result?.evals,
    });

  const { mutate: runPrompts, isPending: runPromptLoading } = useMutation({
    mutationFn: async () => {
      const response = await axios.get(
        endpoints.develop.getDatasetDetail(dataset),
        {},
      );
      return response.data;
    },
    onSuccess: (data) => {
      setMainData(
        data?.result?.columnConfig ?? data?.result?.column_config ?? [],
      );
    },
  });

  // Whether custom code runs is the deployment's choice, so ask the server.
  const codeColumnIds = useMemo(
    () => (mainData ?? []).filter(usesCode).map((item) => item.id),
    [mainData],
  );
  const { data: refusals, isLoading: isLoadingRefusals } = useQuery({
    queryFn: () => readCodeRefusals(codeColumnIds),
    queryKey: ["develop", "code-column-refusals", dataset, codeColumnIds],
    enabled: codeColumnIds.length > 0,
  });

  const loading =
    isLoadingUserEvalList || runPromptLoading || isLoadingRefusals;

  const rowSelection = useMemo(() => {
    return {
      mode: "multiRow",
      checkboxes: true,
      headerCheckbox: false,
      enableSelectionWithoutKeys: true,
      enableClickSelection: true,
      isRowSelectable: (node) => !node?.data?.refusal,
    };
  }, []);

  useEffect(() => {
    if (!mainData) {
      runPrompts();
    }
  }, [mainData, runPrompts]);

  const rowData = useMemo(() => {
    if (datasetUserEvalList && mainData) {
      // The columns an item writes and `dependsOn` put it after the ones it
      // reads (runOnRows.js startPicked, which adds what a prompt reads).
      const columnsBySource = (originType) =>
        new Map(
          mainData
            .filter((item) => getOriginType(item) === originType)
            .map((item) => [getSourceId(item), item]),
        );
      const evalColumns = columnsBySource("evaluation");
      const reasonColumns = columnsBySource("evaluation_reason");
      return [
        ...datasetUserEvalList.map((item) => ({
          content: item?.name || item?.evalTemplateName,
          field: item?.id,
          originType: "eval",
          columnId: evalColumns.get(item?.id)?.id,
          columnName: evalColumns.get(item?.id)?.name,
          reasonColumnId: reasonColumns.get(item?.id)?.id,
          reasonColumnName: reasonColumns.get(item?.id)?.name,
          dependsOn: getEvalDependencyIds(item, mainData),
          surelyReads: getEvalDependencyIds(item, mainData, { onlySure: true }),
        })),
        ...mainData.filter(isRunnableColumn).map((item) => ({
          content: item?.name,
          field:
            getOriginType(item) === "run_prompt" ? getSourceId(item) : item?.id,
          originType: getOriginType(item),
          columnId: item?.id,
          columnName: item?.name,
          dependsOn: getColumnDependencyIds(item, mainData),
          refusal: refusals?.[item?.id],
        })),
      ];
    }
    return [];
  }, [datasetUserEvalList, mainData, refusals]);

  const columnDefs = [
    // {
    //   headerCheckboxSelection: true,
    //   checkboxSelection: true,
    //   width: 50,

    // },
    {
      field: "content",
      flex: 1,
      cellStyle: { display: "flex", alignItems: "center" },
      cellRendererSelector: ({ data }) =>
        data?.refusal ? { component: RefusedColumn } : undefined,
    },
  ];

  const onSelectionChanged = () => {
    const selectedRows = gridRef?.current?.api?.getSelectedRows();
    setIsData(selectedRows.length > 0);
  };

  return (
    <DialogContent sx={{ padding: 0, margin: 0 }}>
      {loading ? (
        <Stack
          sx={{ my: theme.spacing(0.8) }}
          direction={"column"}
          gap={theme.spacing(1)}
        >
          {Array(10)
            .fill(0)
            .map((_, index) => (
              <Skeleton
                key={index}
                variant="text"
                height={30}
                width={100 * (Math.random() + 3)}
              />
            ))}
        </Stack>
      ) : (
        <div className="ag-theme-alpine">
          <AgGridReact
            ref={gridRef}
            theme={agThemeWithoutGrid}
            gridOptions={{
              suppressCellSelection: true,
              cellFocused: false,
            }}
            columnDefs={columnDefs}
            rowData={rowData}
            domLayout="autoHeight"
            rowSelection={rowSelection}
            rowHeight={ROW_HEIGHT.default}
            headerHeight={0}
            overlayNoRowsTemplate={
              '<span style="padding: 10px; color: var(--text-muted);">No data available</span>'
            }
            onSelectionChanged={onSelectionChanged}
          />
        </div>
      )}
    </DialogContent>
  );
};

RunEvals.propTypes = {
  setIsData: PropTypes.func,
  gridRef: PropTypes.any,
};

export default RunEvals;
