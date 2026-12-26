import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Stack,
  Tab,
  TextField,
  Typography,
} from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";

/**
 * Eval Task source selector. New tasks run on live trace traffic.
 *
 * When the source is a dataset, lets the user pick a workspace dataset, inspect
 * pre-filled URL row/version scope, and configure evaluator variable-to-column
 * mappings cleanly without schema migrations.
 */
const TaskSourceSelector = ({
  sourceType = "trace",
  onSourceTypeChange,
  datasetId = "",
  datasetName = "",
  datasetVersionId = "",
  rowIds = null,
  columnMapping = {},
  onDatasetChange,
  onDatasetVersionChange,
  onClearRowIds,
  onColumnMappingChange,
  locked = false,
  datasets: providedDatasets = null,
}) => {
  const [fetchedDatasets, setFetchedDatasets] = useState([]);
  const [loadingDatasets, setLoadingDatasets] = useState(false);

  // Convert object mapping into editable rows so users can type partial keys smoothly.
  const [mappingRows, setMappingRows] = useState(() =>
    Object.entries(columnMapping || {}).map(([variable, column]) => ({
      variable,
      column,
    })),
  );

  useEffect(() => {
    if (sourceType !== "dataset" || Array.isArray(providedDatasets)) return;
    let active = true;
    setLoadingDatasets(true);
    const url = endpoints?.develop?.getDatasets?.();
    if (!url) {
      setLoadingDatasets(false);
      return;
    }
    axios
      .get(url)
      .then((res) => {
        if (!active) return;
        const list = res?.data?.result?.datasets || res?.data?.result || [];
        setFetchedDatasets(Array.isArray(list) ? list : []);
      })
      .catch(() => {
        if (active) setFetchedDatasets([]);
      })
      .finally(() => {
        if (active) setLoadingDatasets(false);
      });
    return () => {
      active = false;
    };
  }, [sourceType, providedDatasets]);

  const datasetOptions = useMemo(() => {
    const base = Array.isArray(providedDatasets)
      ? providedDatasets
      : fetchedDatasets;
    const normalized = base.map((item) => ({
      id: String(item.id || item.datasetId || item.dataset_id || ""),
      name: item.name || item.id || "",
      rowCount: item.row_count ?? item.rowCount ?? null,
    }));
    if (datasetId && !normalized.some((item) => item.id === datasetId)) {
      normalized.unshift({
        id: datasetId,
        name: datasetName || datasetId,
        rowCount: null,
      });
    }
    return normalized;
  }, [providedDatasets, fetchedDatasets, datasetId, datasetName]);

  const emitMapping = (nextRows) => {
    setMappingRows(nextRows);
    const cleaned = {};
    for (const row of nextRows) {
      const k = (row.variable || "").trim();
      const v = (row.column || "").trim();
      if (k && v) {
        cleaned[k] = v;
      }
    }
    onColumnMappingChange?.(cleaned);
  };

  const handleAddMappingRow = () => {
    emitMapping([...mappingRows, { variable: "", column: "" }]);
  };

  const handleUpdateMappingRow = (index, field, value) => {
    const nextRows = mappingRows.map((row, idx) =>
      idx === index ? { ...row, [field]: value } : row,
    );
    emitMapping(nextRows);
  };

  const handleRemoveMappingRow = (index) => {
    emitMapping(mappingRows.filter((_, idx) => idx !== index));
  };

  const handleSelectDataset = (nextId) => {
    const picked = datasetOptions.find((item) => item.id === nextId) || null;
    onDatasetChange?.(
      picked || (nextId ? { id: nextId, name: nextId } : null),
    );
  };

  return (
    <Box
      data-testid="task-source-selector"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Box>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ fontSize: "11px", display: "block", mb: 0.75 }}
        >
          Evaluation source
        </Typography>
        <SegmentedTabs
          value={sourceType}
          onChange={(_, val) => {
            if (!locked && val) onSourceTypeChange?.(val);
          }}
          sx={{ width: "fit-content" }}
        >
          <Tab
            value="trace"
            disabled={locked && sourceType !== "trace"}
            label={
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                <Iconify icon="solar:map-point-wave-linear" width={13} />
                Live trace traffic
              </Box>
            }
          />
          {/* Shown only on a task that already has a dataset source: a new
              task cannot pick one until dataset rows are really evaluated. */}
          {sourceType === "dataset" && (
            <Tab
              value="dataset"
              label={
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                  <Iconify icon="solar:database-linear" width={13} />
                  Dataset
                </Box>
              }
            />
          )}
        </SegmentedTabs>
      </Box>

      {sourceType === "dataset" && (
        <Box
          sx={{
            p: 1.5,
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
            display: "flex",
            flexDirection: "column",
            gap: 1.5,
          }}
        >
          <TextField
            select
            SelectProps={{ native: true }}
            size="small"
            fullWidth
            required
            disabled={locked || loadingDatasets}
            label="Select dataset"
            value={datasetId}
            onChange={(e) => handleSelectDataset(e.target.value)}
            InputLabelProps={{ shrink: true }}
            helperText={
              datasetId
                ? "All rows in this dataset will be scored idempotently."
                : "Choose the dataset to evaluate."
            }
          >
            <option value="">
              {loadingDatasets ? "Loading datasets..." : "Choose a dataset"}
            </option>
            {datasetOptions.map((ds) => (
              <option key={ds.id} value={ds.id}>
                {ds.rowCount != null ? `${ds.name} (${ds.rowCount} rows)` : ds.name}
              </option>
            ))}
          </TextField>

          <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
            {Array.isArray(rowIds) && rowIds.length > 0 ? (
              <Chip
                size="small"
                color="primary"
                variant="outlined"
                label={`Scoped to ${rowIds.length} selected row${rowIds.length === 1 ? "" : "s"}`}
                onDelete={!locked && onClearRowIds ? onClearRowIds : undefined}
              />
            ) : (
              <Chip
                size="small"
                variant="outlined"
                label="Scope: entire dataset"
              />
            )}
            {datasetVersionId && (
              <Chip
                size="small"
                variant="outlined"
                label={`Version: ${datasetVersionId}`}
              />
            )}
          </Stack>

          {!locked && onDatasetVersionChange && (
            <TextField
              size="small"
              fullWidth
              label="Dataset version ID (optional)"
              placeholder="Leave blank to score latest version"
              value={datasetVersionId}
              onChange={(e) => onDatasetVersionChange(e.target.value)}
            />
          )}

          {/* Column mapping editor */}
          <Box>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                mb: 0.75,
              }}
            >
              <Typography variant="caption" fontWeight={600}>
                Column mapping (optional)
              </Typography>
              {!locked && (
                <Button
                  size="small"
                  variant="text"
                  onClick={handleAddMappingRow}
                  startIcon={<Iconify icon="solar:add-linear" width={13} />}
                >
                  Add column mapping
                </Button>
              )}
            </Box>

            {mappingRows.length === 0 ? (
              <Typography variant="caption" color="text.secondary">
                No custom mapping set — evaluator inputs match dataset column names directly.
              </Typography>
            ) : (
              <Stack spacing={1}>
                {mappingRows.map((row, idx) => (
                  <Stack
                    key={idx}
                    direction="row"
                    spacing={1}
                    alignItems="center"
                  >
                    <TextField
                      size="small"
                      label={`Eval input variable ${idx + 1}`}
                      placeholder="e.g. input"
                      value={row.variable}
                      disabled={locked}
                      onChange={(e) =>
                        handleUpdateMappingRow(idx, "variable", e.target.value)
                      }
                      sx={{ flex: 1 }}
                    />
                    <Typography variant="caption" color="text.secondary">
                      →
                    </Typography>
                    <TextField
                      size="small"
                      label={`Dataset column ${idx + 1}`}
                      placeholder="e.g. prompt"
                      value={row.column}
                      disabled={locked}
                      onChange={(e) =>
                        handleUpdateMappingRow(idx, "column", e.target.value)
                      }
                      sx={{ flex: 1 }}
                    />
                    {!locked && (
                      <IconButton
                        size="small"
                        aria-label={`Remove mapping ${idx + 1}`}
                        onClick={() => handleRemoveMappingRow(idx)}
                      >
                        <Iconify icon="solar:close-linear" width={13} />
                      </IconButton>
                    )}
                  </Stack>
                ))}
              </Stack>
            )}
          </Box>
        </Box>
      )}
    </Box>
  );
};

TaskSourceSelector.propTypes = {
  sourceType: PropTypes.oneOf(["trace", "dataset"]),
  onSourceTypeChange: PropTypes.func,
  datasetId: PropTypes.string,
  datasetName: PropTypes.string,
  datasetVersionId: PropTypes.string,
  rowIds: PropTypes.arrayOf(PropTypes.string),
  columnMapping: PropTypes.object,
  onDatasetChange: PropTypes.func,
  onDatasetVersionChange: PropTypes.func,
  onClearRowIds: PropTypes.func,
  onColumnMappingChange: PropTypes.func,
  locked: PropTypes.bool,
  datasets: PropTypes.array,
};

export default TaskSourceSelector;
