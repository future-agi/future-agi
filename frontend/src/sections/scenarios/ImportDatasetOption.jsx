import {
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControlLabel,
  FormGroup,
  FormHelperText,
  Stack,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef } from "react";
import { useController, useWatch } from "react-hook-form";
import {
  useDevelopDatasetList,
  useGetDatasetColumns,
} from "src/api/develop/develop-detail";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import { MIN_DATASET_ROWS } from "./common";

const EXCLUDED_COLUMN_SOURCES = new Set([
  "experiment",
  "experiment_evaluation",
  "experiment_evaluation_tags",
  "evaluation",
  "evaluation_tags",
  "evaluation_reason",
  "optimisation_evaluation",
  "optimisation_evaluation_tags",
]);

const ImportDatasetOption = ({ control }) => {
  const { data } = useDevelopDatasetList();

  const datasetList = useMemo(() => {
    return data?.map((dataset) => ({
      label: dataset.name,
      value: dataset.datasetId,
      rowCount: dataset.rowCount ?? dataset.row_count, // tolerate either casing
    }));
  }, [data]);

  const selectedDatasetId = useWatch({ control, name: "config.datasetId" });
  const selected = useMemo(
    () => datasetList?.find((d) => d.value === selectedDatasetId),
    [datasetList, selectedDatasetId],
  );
  const hasRowCount = selected && typeof selected.rowCount === "number";
  const isTooSmall = hasRowCount && selected.rowCount < MIN_DATASET_ROWS;

  const { data: rawColumns, isLoading: isLoadingColumns } =
    useGetDatasetColumns(
      selectedDatasetId,
      {
        enabled: Boolean(selectedDatasetId),
      },
      { for_scenario: true },
    );

  // When talking to a backend that does not support `for_scenario=true`,
  // GetColumnDetailView returns only OTHERS columns without a `source` key.
  // In that fallback case we keep `selectedColumnIds` omitted so derived
  // columns (e.g. run_prompt) are never silently dropped on Create.
  const hasScenarioColumnSupport = useMemo(
    () =>
      Array.isArray(rawColumns) &&
      rawColumns.some((col) => typeof col?.source === "string"),
    [rawColumns],
  );

  const eligibleColumns = useMemo(() => {
    if (!Array.isArray(rawColumns)) return [];
    return rawColumns
      .filter((col) => col?.id && !EXCLUDED_COLUMN_SOURCES.has(col.source))
      .map((col) => ({
        id: String(col.id),
        name: col.name,
        dataType: col.dataType ?? col.data_type,
      }));
  }, [rawColumns]);

  const {
    field: { value: selectedColumnIds, onChange: onSelectedColumnsChange },
    fieldState: { error: selectedColumnsError },
  } = useController({
    control,
    name: "config.selectedColumnIds",
  });

  const previousDatasetIdRef = useRef(selectedDatasetId);

  useEffect(() => {
    if (previousDatasetIdRef.current !== selectedDatasetId) {
      previousDatasetIdRef.current = selectedDatasetId;
      onSelectedColumnsChange(undefined);
    }
  }, [selectedDatasetId, onSelectedColumnsChange]);

  const allEligibleIds = useMemo(
    () => eligibleColumns.map((col) => col.id),
    [eligibleColumns],
  );

  // `selectedColumnIds === undefined` means "all eligible columns selected"
  // (untouched default or user re-selected every column) so CreateScenarioView
  // omits `selected_column_ids` and the backend copies all eligible columns.
  const currentSelection = useMemo(() => {
    if (!hasScenarioColumnSupport) {
      return allEligibleIds;
    }
    return Array.isArray(selectedColumnIds)
      ? selectedColumnIds
      : allEligibleIds;
  }, [hasScenarioColumnSupport, selectedColumnIds, allEligibleIds]);

  const selectedSet = useMemo(
    () => new Set(currentSelection),
    [currentSelection],
  );

  const allSelected =
    eligibleColumns.length > 0 &&
    eligibleColumns.every((col) => selectedSet.has(col.id));

  const handleToggleColumn = (columnId) => {
    if (!hasScenarioColumnSupport) {
      onSelectedColumnsChange(undefined);
      return;
    }
    const next = selectedSet.has(columnId)
      ? currentSelection.filter((id) => id !== columnId)
      : [...currentSelection, columnId];
    const nextSet = new Set(next);
    const selectsAll =
      eligibleColumns.length > 0 &&
      eligibleColumns.every((col) => nextSet.has(col.id));
    onSelectedColumnsChange(selectsAll ? undefined : next);
  };

  const handleToggleAll = () => {
    if (!hasScenarioColumnSupport) {
      onSelectedColumnsChange(undefined);
      return;
    }
    if (allSelected) {
      onSelectedColumnsChange([]);
    } else {
      onSelectedColumnsChange(undefined);
    }
  };

  const showNoColumnsError =
    !isLoadingColumns &&
    eligibleColumns.length > 0 &&
    Array.isArray(selectedColumnIds) &&
    selectedColumnIds.length === 0;

  return (
    <Box
      sx={{
        backgroundColor: "background.paper",
        borderRadius: "4px",
        padding: 2,
        border: "1px solid",
        borderColor: "background.neutral",
      }}
    >
      <FormSearchSelectFieldControl
        control={control}
        fieldName="config.datasetId"
        label="Choose dataset"
        fullWidth
        placeholder="Select dataset"
        size="small"
        options={datasetList}
        required
      />
      {isTooSmall && (
        <FormHelperText error sx={{ mt: 1 }}>
          {`Selected dataset has only ${selected.rowCount} row${
            selected.rowCount === 1 ? "" : "s"
          }. A minimum of ${MIN_DATASET_ROWS} rows is required to create a scenario.`}
        </FormHelperText>
      )}

      {Boolean(selectedDatasetId) && (
        <Box sx={{ mt: 2 }}>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            sx={{ mb: 1 }}
          >
            <Typography variant="subtitle2" color="text.primary">
              Columns to import
              {!isLoadingColumns && eligibleColumns.length > 0 && (
                <Typography
                  component="span"
                  variant="caption"
                  color="text.secondary"
                  sx={{ ml: 1 }}
                >
                  {`(${currentSelection.length} of ${eligibleColumns.length} selected)`}
                </Typography>
              )}
            </Typography>
            {!isLoadingColumns && eligibleColumns.length > 0 && (
              <Button size="small" variant="text" onClick={handleToggleAll}>
                {allSelected ? "Clear all" : "Select all"}
              </Button>
            )}
          </Stack>

          {isLoadingColumns ? (
            <Stack direction="row" alignItems="center" spacing={1} sx={{ py: 1 }}>
              <CircularProgress size={16} />
              <Typography variant="body2" color="text.secondary">
                Loading columns...
              </Typography>
            </Stack>
          ) : eligibleColumns.length === 0 ? (
            <Typography variant="body2" color="text.secondary">
              No importable columns found in this dataset.
            </Typography>
          ) : (
            <Box
              sx={{
                maxHeight: 200,
                overflowY: "auto",
                border: "1px solid",
                borderColor:
                  selectedColumnsError || showNoColumnsError
                    ? "error.main"
                    : "divider",
                borderRadius: "4px",
                px: 1.5,
                py: 0.5,
              }}
            >
              <FormGroup>
                {eligibleColumns.map((col) => (
                  <FormControlLabel
                    key={col.id}
                    control={
                      <Checkbox
                        size="small"
                        checked={selectedSet.has(col.id)}
                        onChange={() => handleToggleColumn(col.id)}
                      />
                    }
                    label={
                      <Typography variant="body2" color="text.primary">
                        {col.name}
                      </Typography>
                    }
                  />
                ))}
              </FormGroup>
            </Box>
          )}

          {(selectedColumnsError?.message || showNoColumnsError) && (
            <FormHelperText error sx={{ mt: 0.5 }}>
              {selectedColumnsError?.message || "Select at least one column"}
            </FormHelperText>
          )}
        </Box>
      )}
    </Box>
  );
};

ImportDatasetOption.propTypes = {
  control: PropTypes.object,
};

export default ImportDatasetOption;
