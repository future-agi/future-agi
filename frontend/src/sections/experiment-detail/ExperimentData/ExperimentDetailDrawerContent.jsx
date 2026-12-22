import {
  Box,
  ButtonBase,
  Chip,
  Collapse,
  Stack,
  Switch,
  Typography,
  useTheme,
  LinearProgress,
  Skeleton,
  Button,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { PanelIconButton } from "src/sections/common/RowPanel/RowPanelShell";
import { isTextInput } from "src/utils/keyboard-guards";
import ExperimentRowResults from "src/sections/experiment-detail-classic/ExperimentData/ExperimentRowResults";
import {
  buildExperimentRow,
  previewText,
} from "src/sections/experiment-detail-classic/ExperimentData/experimentRowModel";
import DatapointCard from "src/sections/common/DatapointCard";
import AudioDatapointCard from "src/components/custom-audio/AudioDatapointCard";
import ViewDetailsModal from "./ViewDetailsModal";
import { copyToClipboard } from "src/utils/utils";
import { enqueueSnackbar } from "notistack";
import {
  getStatusColor,
  normalizeEvalResult,
} from "src/sections/develop-detail/DataTab/common";
import { ShowComponent } from "src/components/show/ShowComponent";
import SvgColor from "src/components/svg-color/svg-color";
import NumericCell from "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/NumericCell";
import { OutputTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";
import ImageDatapointCard from "src/sections/common/ImageDatapointCard";
import ImagesDatapointCard from "src/sections/common/ImagesDatapointCard";
import DocumentDatapointCard from "src/sections/common/DocumentDatapointCard";
import AgentFlowRenderer from "./AgentFlowRenderer";
import { useAddEvaluationFeebackStore } from "src/sections/develop-detail/states";
import AddEvaluationFeeback from "src/sections/develop-detail/DataTab/AddEvaluationFeeback/AddEvaluationFeeback";

// The drawer is a side panel over the grid, like the dataset row panel.
const PANEL_WIDTH = "min(880px, 100vw)";

// Inputs longer than this fold to three lines with a "Show all" toggle.
const LONG_INPUT_CHARS = 240;

/** Whether an open MUI modal sits above (was opened after) `el`'s own. */
const overlayAbove = (el) => {
  const own = el?.closest?.(".MuiModal-root") ?? null;
  return [
    ...document.querySelectorAll(".MuiModal-root:not(.MuiModal-hidden)"),
  ].some(
    (m) =>
      m !== own &&
      !m.contains(el) &&
      (!own ||
        Boolean(
          own.compareDocumentPosition(m) & Node.DOCUMENT_POSITION_FOLLOWING,
        )),
  );
};

/** Elements that use ↑ / ↓ themselves. */
const ownsArrows = (el) =>
  Boolean(
    el?.closest?.(
      'input[type="radio"], [role="radio"], [role="radiogroup"], [role="listbox"], [role="menu"], [role="option"], select',
    ),
  );

// Skeleton loader for loading states
const SkeletonLoader = () => (
  <Skeleton
    variant="rounded"
    width={80}
    height={24}
    sx={{ borderRadius: 1, margin: "5px" }}
  />
);

export const StatusCellRenderer = (props) => {
  const theme = useTheme();
  const { value } = props;
  const cellValue = value?.cell_value;
  const status = value?.status;
  const outputType = props?.data?.output_type;

  if (status === "running") return <SkeletonLoader />;
  if (status === "error") {
    return (
      <Box
        sx={{
          marginLeft: theme.spacing(1),
          color: theme.palette.error.main,
          fontSize: "11px",
        }}
      >
        Error
      </Box>
    );
  }

  if (outputType === OutputTypes.NUMERIC) {
    return <NumericCell value={cellValue} sx={{ padding: "0 12px" }} />;
  }

  const result = normalizeEvalResult(cellValue, outputType);
  if (result.kind === "empty") return "-";

  const chipSx = (v) => ({
    ...getStatusColor(v, theme),
    transition: "none",
    "&:hover": {
      backgroundColor: getStatusColor(v, theme).backgroundColor,
      boxShadow: "none",
    },
  });

  if (result.kind === "score") {
    const pct = result.score <= 1 ? result.score * 100 : result.score;
    return (
      <Typography
        variant="body2"
        color="text.primary"
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {`${Math.round(pct)}%`}
      </Typography>
    );
  }

  if (result.kind === "passfail") {
    return (
      <Chip
        variant="soft"
        label={result.label}
        size="small"
        sx={chipSx(result.label)}
      />
    );
  }

  const first = result.items[0];
  return (
    <Box>
      <Chip
        variant="soft"
        label={first}
        size="small"
        sx={{ ...chipSx(first), marginRight: "10px" }}
      />
      {result.items.length > 1 && (
        <CustomTooltip
          show
          title={result.items.slice(1).join(", ")}
          arrow
          size="small"
        >
          <Chip
            variant="soft"
            label={`+${result.items.length - 1}`}
            size="small"
            sx={{ ...chipSx(first), cursor: "default" }}
          />
        </CustomTooltip>
      )}
    </Box>
  );
};

StatusCellRenderer.propTypes = {
  value: PropTypes.shape({
    cell_value: PropTypes.any,
    cellValue: PropTypes.any,
    status: PropTypes.string,
  }),
  data: PropTypes.shape({
    output_type: PropTypes.string,
    outputType: PropTypes.string,
  }),
};

export default function ExperimentDetailDrawerContent({
  onClose,
  row,
  columnConfig,
  showDiff,
  setShowDiff,
  handleToggleDiff,
  nextRowId,
  prevRowId,
  handleFetchNextRow,
  handleFetchPrevRow,
  isPending,
  handleRefetchRowData,
  refreshGrid,
  showDiffModeButton = false,
}) {
  // State management
  const [indColsDifTracker, setIndColsDifTracker] = useState({});
  const [activeTab, setActiveTab] = useState("");
  const [openDetailRow, setOpenDetailRow] = useState(null);
  // Grid rows carry row_id (the rows API); rowId is the older client key.
  const rowIdValue = row?.row_id ?? row?.rowId;
  const handleCopyRowId = () => {
    if (!rowIdValue) return;
    copyToClipboard(rowIdValue);
    enqueueSnackbar("Copied to clipboard", { variant: "success" });
  };
  // Setups whose full output is open; kept while paging rows.
  const [expanded, setExpanded] = useState([]);
  const [openInputs, setOpenInputs] = useState([]);
  const rootRef = useRef(null);
  const [inputsOpen, setInputsOpen] = useState(false);
  const { inputs, setups, evalNames } = useMemo(
    () => buildExperimentRow(columnConfig),
    [columnConfig],
  );
  const { setAddEvaluationFeeback } = useAddEvaluationFeebackStore();

  // Column grouping logic - separates individual columns from dataset columns
  const { individualCols: _individualCols, datasetCols } = useMemo(() => {
    const grouping = {};
    const individualCols = [];
    const datasetCols = [];

    // Group columns by their group ID
    for (const item of columnConfig) {
      if (!grouping[item?.group?.id]) {
        grouping[item?.group?.id] = [];
      }
      grouping[item?.group?.id].push(item);
    }
    // Separate individual columns from dataset columns
    for (const [_, value] of Object.entries(grouping)) {
      if (value.length === 1) {
        const col = value?.[0];
        const isBaseColumn = col?.is_base_column;
        const originType = col?.origin_type || col?.group?.origin;
        const isExperimentType =
          originType === "Experiment" || originType === "experiment";

        // Add to datasetCols if base column or experiment type, otherwise to individualCols
        if (isBaseColumn || isExperimentType) {
          datasetCols.push(col);
        } else {
          individualCols.push(col);
        }
      } else if (value.length > 1 && value[0]?.group?.origin === "Experiment") {
        // For agent columns, push only the final output
        const isAgentGroup = value[0]?.is_agent || value[0]?.isAgent;
        if (isAgentGroup) {
          const finalCol = value.find((col) => col?.is_final || col?.isFinal);
          if (finalCol) {
            // Attach all grouped columns as extra data for the renderer
            datasetCols.push({
              ...finalCol,
              agentGroupedColumns: value,
            });
          }
        } else {
          // Sort to match grid order: alphabetical by base name, -reason after base
          const firstCol = value[0];
          const rest = value.slice(1);
          // eslint-disable-next-line no-shadow
          rest.sort((a, b) => {
            const nameA = a?.name || "";
            const nameB = b?.name || "";
            const baseA = nameA.replace(/-reason$/, "");
            const baseB = nameB.replace(/-reason$/, "");
            if (baseA !== baseB) return baseA.localeCompare(baseB);
            if (nameA.endsWith("-reason") && !nameB.endsWith("-reason"))
              return 1;
            if (!nameA.endsWith("-reason") && nameB.endsWith("-reason"))
              return -1;
            return 0;
          });

          datasetCols.push(firstCol, ...rest);
        }
      }
    }
    return { individualCols, datasetCols };
  }, [columnConfig]);

  // Effect to handle diff tracking for dataset columns
  useEffect(() => {
    if (isPending) return;
    if (datasetCols?.length > 0) {
      const diffTracker = {};
      for (const datasetCol of datasetCols) {
        if (row?.[datasetCol?.id]?.cell_diff_value) {
          diffTracker[datasetCol?.id] = showDiff;
        }
      }

      setIndColsDifTracker(diffTracker);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [datasetCols, row, isPending]);

  // Handle diff toggle for individual columns
  const handleToggleDiffForSingleCol = (datasetColId, tabValue) => {
    const copy = { ...indColsDifTracker };
    if (datasetColId in copy) {
      copy[datasetColId] = Boolean(tabValue === "difference");
    }

    if (Object.keys(copy).length < 1) return;

    const isAllDiffOn = Object.values(copy).every((val) => val === true);
    setShowDiff(isAllDiffOn);
    setIndColsDifTracker(copy);
    setActiveTab(isAllDiffOn ? "difference" : "");
  };

  // Effect to sync diff state with individual column trackers
  useEffect(() => {
    const copy = { ...indColsDifTracker };
    if (Object.keys(copy).length < 1) return;

    const isAllDiffOn = Object.values(copy).every((val) => val === true);
    setShowDiff(isAllDiffOn);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [indColsDifTracker]);

  // J / ↓ next row, K / ↑ previous row (not while typing or in a dialog).
  useEffect(() => {
    const onKey = (e) => {
      if (e.metaKey || e.ctrlKey || e.altKey || isTextInput(e.target)) return;
      // A dialog or drawer opened over this one (eval details, Add feedback)
      // owns the keys. MUI portals each modal to the end of <body>, so one
      // opened later sits after this drawer's own modal.
      if (overlayAbove(rootRef.current)) return;
      const k = e.key.toLowerCase();
      // ↑ / ↓ stay with radios, lists and menus.
      if ((k === "arrowdown" || k === "arrowup") && ownsArrows(e.target))
        return;
      if ((k === "j" || k === "arrowdown") && !nextRowId && !isPending) {
        e.preventDefault();
        handleFetchNextRow?.();
      } else if ((k === "k" || k === "arrowup") && !prevRowId && !isPending) {
        e.preventDefault();
        handleFetchPrevRow?.();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [nextRowId, prevRowId, isPending, handleFetchNextRow, handleFetchPrevRow]);

  const toggleInput = (id) =>
    setOpenInputs((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );

  const toggleSetup = (id) =>
    setExpanded((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );

  const openEval = (evalCol, setupCol) => {
    const evalData = row?.[evalCol?.id];
    if (!evalData) return;
    setOpenDetailRow({
      ...evalCol,
      ...evalData,
      headerName: `${setupCol?.name}-${evalCol?.group?.name}`,
      evalName: evalCol?.group?.name,
      evalId: evalCol?.id,
      rowId: evalData?.cellRowId,
      sourceId: evalCol?.sourceId,
    });
  };

  // Show loading state when data is being fetched
  if (isPending && !row) {
    return (
      <Box
        sx={{
          width: PANEL_WIDTH,
          padding: "16px",
          height: "100%",
          display: "flex",
          gap: 1,
          flexDirection: "column",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Skeleton variant="text" width={200} height={32} />
          <Stack direction={"row"} gap={"12px"} alignItems={"center"}>
            <Skeleton variant="rectangular" width={100} height={32} />
            <Skeleton variant="rectangular" width={80} height={32} />
            <Skeleton variant="rectangular" width={80} height={32} />
            <Skeleton variant="circular" width={32} height={32} />
          </Stack>
        </Box>
        <LinearProgress />
        <Box sx={{ padding: 4, textAlign: "center" }}>
          <Typography variant="body2" color="text.secondary">
            Loading experiment data...
          </Typography>
        </Box>
      </Box>
    );
  }

  const renderDatapoint = (col, row) => {
    if (col.data_type === "audio") {
      return <AudioDatapointCard value={row?.[col.id]} column={col} />;
    }

    if (col?.data_type === "image") {
      return (
        <ImageDatapointCard
          value={row?.[col.id]}
          column={{ ...col, headerName: col?.name, status: col?.status }}
        />
      );
    }

    if (col?.data_type === "images") {
      return (
        <ImagesDatapointCard
          value={row?.[col.id]}
          column={{ ...col, headerName: col?.name, status: col?.status }}
        />
      );
    }

    if (col?.data_type === "document") {
      return (
        <DocumentDatapointCard
          value={row?.[col.id]}
          column={{ ...col, headerName: col?.name, status: col?.status }}
        />
      );
    }

    // Render agent flow for agent columns
    if (col?.is_agent) {
      // Use agentGroupedColumns (FE-derived alias set at line 226) if available, otherwise find them
      const groupedAgentColumns =
        col?.agentGroupedColumns ||
        datasetCols.filter(
          (c) => c?.group?.id === col?.group?.id && c?.is_agent,
        );

      if (groupedAgentColumns.length > 0) {
        // Extract values from each grouped column in order
        // eslint-disable-next-line no-shadow
        const outputs = groupedAgentColumns.map((agentCol) => {
          const cellData = row?.[agentCol?.id] || {};
          return {
            ...cellData,
            // The row-diff API returns the diff as cell_diff_value;
            // DatapointCard reads it as cellDiffValue.
            ...(Array.isArray(cellData?.cell_diff_value)
              ? { cellDiffValue: cellData.cell_diff_value }
              : {}),
            columnName: agentCol?.name,
            isFinal: agentCol?.is_final,
          };
        });

        return (
          <AgentFlowRenderer
            outputs={outputs}
            showDiff={
              row?.[col?.id]?.cell_diff_value ||
              Array.isArray(row?.[col?.id]?.cell_value)
            }
            onDiffClick={(tabValue) =>
              handleToggleDiffForSingleCol(col?.id, tabValue)
            }
            activeTab={
              !activeTab && indColsDifTracker[col?.id]
                ? "difference"
                : indColsDifTracker[col?.id] === false
                  ? activeTab
                  : ""
            }
            indColsDifTracker={indColsDifTracker}
            colId={col?.id}
          />
        );
      }
    }

    // Reads come off the BE row shape (cell_value / cell_diff_value, snake_case);
    // writes use the DatapointCard prop names (cellValue / cellDiffValue, camelCase).
    // Grid diff mode carries the diff in cell_value; the row-diff API returns
    // it in cell_diff_value.
    const diffWords = Array.isArray(row?.[col.id]?.cell_value)
      ? row?.[col.id]?.cell_value
      : row?.[col.id]?.cell_diff_value;
    const value = {
      ...(row?.[col.id] || {}),
      ...(indColsDifTracker?.[col?.id] && Array.isArray(diffWords)
        ? { cellDiffValue: diffWords }
        : {
            cellValue: Array.isArray(row?.[col.id]?.cell_value)
              ? row?.[col.id]?.cell_value
                  .filter(
                    (item) =>
                      item.status === "default" || item.status === "added",
                  )
                  .map((item) => item.text)
                  .join(" ") // if array but not diff tab filter normal text from the array
              : row?.[col?.id]?.cell_value,
          }),
    };

    return (
      <DatapointCard
        value={value}
        showDiff={
          row?.[col?.id]?.cell_diff_value ||
          Array.isArray(row?.[col?.id]?.cell_value)
        }
        column={{
          dataType: col?.data_type,
          headerName: col?.name,
        }}
        onDiffClick={(tabValue) =>
          handleToggleDiffForSingleCol(col?.id, tabValue)
        }
        activeTab={
          !activeTab && indColsDifTracker[col?.id]
            ? "difference"
            : indColsDifTracker[col?.id] === false
              ? activeTab
              : ""
        }
        indColsDifTracker={indColsDifTracker}
      />
    );
  };

  const toggleAllDiff = () => {
    setIndColsDifTracker((prev) => {
      const updated = {};
      for (const key in prev) {
        updated[key] = !showDiff;
      }
      return updated;
    });
    setActiveTab(showDiff ? "raw" : "");
    handleToggleDiff();
  };

  return (
    <>
      <Box
        ref={rootRef}
        data-testid="experiment-row-drawer"
        sx={{
          width: PANEL_WIDTH,
          height: "100%",
          display: "flex",
          flexDirection: "column",
          bgcolor: "background.paper",
        }}
      >
        {/* Header: ▲ ▼ · Row n · copy ID … diff · ✕ (the row panel's) */}
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{
            px: 1.5,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <PanelIconButton
            title="Previous row"
            hintTitle="Previous row (K)"
            icon="solar:alt-arrow-up-linear"
            onClick={handleFetchPrevRow}
            disabled={Boolean(prevRowId || isPending)}
          />
          <PanelIconButton
            title="Next row"
            hintTitle="Next row (J)"
            icon="solar:alt-arrow-down-linear"
            onClick={handleFetchNextRow}
            disabled={Boolean(nextRowId || isPending)}
          />
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            color="text.primary"
            sx={{ ml: 0.5 }}
          >
            {typeof row?.index === "number" ? `Row ${row.index + 1}` : "Row"}
          </Typography>
          <ShowComponent condition={!!rowIdValue}>
            <PanelIconButton
              title="Copy row ID"
              icon="solar:copy-linear"
              onClick={handleCopyRowId}
            />
          </ShowComponent>
          <Box sx={{ flex: 1 }} />
          <ShowComponent condition={showDiff}>
            <Stack direction="row" gap={1} sx={{ mr: 0.5 }}>
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                <SvgColor
                  src="/icons/datasets/diff_pencil.svg"
                  sx={{
                    height: "12px",
                    width: "12px",
                    color: "status.danger.fg",
                  }}
                />
                <Typography typography="s3" color="status.danger.fg">
                  Missing text
                </Typography>
              </Box>
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                <SvgColor
                  src="/icons/datasets/diff_pencil.svg"
                  sx={{
                    height: "12px",
                    width: "12px",
                    color: "status.success.fg",
                  }}
                />
                <Typography typography="s3" color="status.success.fg">
                  New text
                </Typography>
              </Box>
            </Stack>
          </ShowComponent>
          <ShowComponent condition={showDiffModeButton}>
            <Button
              size="small"
              variant="outlined"
              onClick={toggleAllDiff}
              sx={{ color: "text.primary", gap: 0.5, pr: 0.5 }}
            >
              Show diff
              <Switch size="small" checked={Boolean(showDiff)} />
            </Button>
          </ShowComponent>
          <PanelIconButton
            title="Close"
            hintTitle="Close (Esc)"
            icon="solar:close-linear"
            onClick={onClose}
          />
        </Stack>

        {isPending && <LinearProgress sx={{ height: 2, flexShrink: 0 }} />}

        <Box sx={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
          {/* Inputs: the dataset fields this row ran on, shown once */}
          <ShowComponent condition={inputs.length > 0}>
            <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
              <ButtonBase
                onClick={() => setInputsOpen((v) => !v)}
                aria-expanded={inputsOpen}
                data-testid="experiment-row-inputs-toggle"
                sx={{
                  width: "100%",
                  justifyContent: "flex-start",
                  gap: 0.75,
                  px: 2,
                  py: 1,
                }}
              >
                <Iconify
                  icon={
                    inputsOpen
                      ? "solar:alt-arrow-down-linear"
                      : "solar:alt-arrow-right-linear"
                  }
                  width={14}
                  sx={{ color: "text.disabled" }}
                />
                <Typography typography="s2" fontWeight="fontWeightMedium">
                  Inputs
                </Typography>
                <Typography typography="s3" color="text.secondary">
                  {inputs.length} {inputs.length === 1 ? "field" : "fields"}
                </Typography>
              </ButtonBase>
              <Collapse in={inputsOpen} unmountOnExit>
                <Box
                  data-testid="experiment-row-inputs"
                  sx={{
                    display: "grid",
                    gridTemplateColumns: "160px minmax(0, 1fr)",
                    columnGap: 2,
                    rowGap: 0.75,
                    px: 2,
                    pb: 1.5,
                  }}
                >
                  {inputs.map((col) => {
                    const text = previewText(row?.[col.id]);
                    const isLong = text.length > LONG_INPUT_CHARS;
                    const inputOpen = openInputs.includes(col.id);
                    return (
                      <React.Fragment key={col.id}>
                        <Typography
                          typography="s2"
                          color="text.secondary"
                          noWrap
                          title={col.name}
                        >
                          {col.name}
                        </Typography>
                        {["audio", "image", "images", "document"].includes(
                          col?.data_type,
                        ) ? (
                          <Box>{renderDatapoint(col, row)}</Box>
                        ) : (
                          <Box sx={{ minWidth: 0 }}>
                            <Typography
                              typography="s2"
                              color={text ? "text.primary" : "text.disabled"}
                              title={isLong && !inputOpen ? text : undefined}
                              sx={{
                                display: "-webkit-box",
                                WebkitLineClamp: inputOpen ? "unset" : 3,
                                WebkitBoxOrient: "vertical",
                                overflow: "hidden",
                                wordBreak: "break-word",
                              }}
                            >
                              {text || "—"}
                            </Typography>
                            {isLong && (
                              <ButtonBase
                                onClick={() => toggleInput(col.id)}
                                aria-expanded={inputOpen}
                                data-testid="experiment-row-input-more"
                                sx={{
                                  mt: 0.25,
                                  typography: "s3",
                                  color: "primary.main",
                                  borderRadius: 0.5,
                                }}
                              >
                                {inputOpen ? "Show less" : "Show all"}
                              </ButtonBase>
                            )}
                          </Box>
                        )}
                      </React.Fragment>
                    );
                  })}
                </Box>
              </Collapse>
            </Box>
          </ShowComponent>

          {/* Results: every setup's output and scores in one table */}
          <Box sx={{ px: 1 }}>
            {setups.length ? (
              <ExperimentRowResults
                row={row}
                columnConfig={columnConfig}
                setups={setups}
                evalNames={evalNames}
                expanded={expanded}
                onToggle={toggleSetup}
                renderScore={(evalCol) => (
                  <StatusCellRenderer
                    value={row?.[evalCol.id]}
                    data={evalCol}
                  />
                )}
                onOpenEval={openEval}
                renderOutput={(col) => renderDatapoint(col, row)}
              />
            ) : (
              <Typography typography="s2" color="text.secondary" sx={{ p: 2 }}>
                No experiment outputs for this row
              </Typography>
            )}
          </Box>
        </Box>

        {/* Key hints, as on the dataset row panel */}
        <Stack
          direction="row"
          gap={1.5}
          sx={{
            px: 2,
            py: 0.75,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
            color: "text.secondary",
            typography: "s3",
          }}
        >
          {[
            ["J", "next"],
            ["K", "prev"],
            ["Esc", "close"],
          ].map(([k, label]) => (
            <Box
              key={k}
              component="span"
              sx={{ display: "inline-flex", gap: 0.5, alignItems: "center" }}
            >
              <Box
                component="kbd"
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 0.5,
                  px: 0.5,
                  fontFamily: "inherit",
                  fontSize: "inherit",
                }}
              >
                {k}
              </Box>
              {label}
            </Box>
          ))}
        </Stack>
      </Box>
      {openDetailRow && (
        <ViewDetailsModal
          open={true}
          onClose={() => setOpenDetailRow(null)}
          data={openDetailRow}
          refreshGrid={refreshGrid}
          handleRefetchRowData={handleRefetchRowData}
          isRefetching={isPending}
          onAddFeedbackClick={(evalData) => {
            if (!evalData?.group?.id || !evalData?.id) return;
            setAddEvaluationFeeback({
              ...evalData,
              userEvalMetricId: evalData?.group?.id,
              sourceId: evalData?.id,
              value:
                evalData?.value ?? evalData?.output ?? evalData?.cell_value,
              rowData: { row_id: row?.row_id },
            });
            setOpenDetailRow(null);
          }}
        />
      )}

      <AddEvaluationFeeback module="experiment" onRefreshGrid={refreshGrid} />
    </>
  );
}

ExperimentDetailDrawerContent.propTypes = {
  onClose: PropTypes.func,
  row: PropTypes.object,
  columnConfig: PropTypes.array,
  showDiff: PropTypes.bool,
  setShowDiff: PropTypes.func,
  handleToggleDiff: PropTypes.func,
  nextRowId: PropTypes.bool,
  prevRowId: PropTypes.bool,
  handleFetchNextRow: PropTypes.func,
  handleFetchPrevRow: PropTypes.func,
  isPending: PropTypes.bool,
  handleRefetchRowData: PropTypes.func,
  refreshGrid: PropTypes.func,
  diffMode: PropTypes.bool,
  showDiffModeButton: PropTypes.bool,
};
