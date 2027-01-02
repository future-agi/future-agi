import {
  Box,
  CircularProgress,
  IconButton,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useRef, useEffect, useState } from "react";
import { RUN_STATUS } from "src/utils/runStatus";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { EvalColumnStatusIcon } from "./EvalColumnStatusIcon";
import CustomTooltip from "src/components/tooltip";
import ColumnStatsPopover from "./ColumnStatsPopover";
import {
  ROLE_TAG,
  averagesLine,
  statsLine,
} from "src/sections/develop-detail/DataTab/DataGrid/dataGridView";
import {
  addColumnFilter,
  statsActionFilter,
} from "src/sections/develop-detail/DataTab/DataGrid/gridFilterActions";
import { useDataGridViewStore } from "src/sections/develop-detail/DataTab/DataGrid/useDataGridView";
import { useStickyHeaderLabel } from "src/sections/develop-detail/DataTab/DataGrid/stickyHeaderLabel";
import {
  RefreshStatus,
  StatusTypes,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

// RunPrompter reports the job outcome, independently of individual cell errors.
const promptIcons = {
  not_started: "solar:minus-circle-linear",
  queued: "solar:hourglass-linear",
  running: null,
  completed: "solar:check-circle-linear",
  failed: "solar:danger-circle-linear",
  partialcompleted: "solar:danger-triangle-linear",
  cancelled: "solar:stop-circle-linear",
};

function renderPromptStatus(status) {
  let key = String(status).toLowerCase();
  if (key === "notstarted") key = "not_started";
  else if (key === "error") key = "failed";
  else if (RefreshStatus.includes(status)) key = "running";
  if (!Object.hasOwn(promptIcons, key)) return null;

  const { label, role } = RUN_STATUS[key];
  const title = `Run Prompt: ${label}`;
  return (
    <Tooltip title={title} arrow>
      <Box
        role="status"
        aria-label={title}
        sx={{ display: "flex", flexShrink: 0, color: `status.${role}.fg` }}
      >
        {key === "running" ? (
          <CircularProgress size={14} color="inherit" />
        ) : (
          <Iconify icon={promptIcons[key]} width={16} />
        )}
      </Box>
    </Tooltip>
  );
}

const ROLE_TAG_COLOR = {
  input: "text.secondary",
  expected: "success.dark",
  metadata: "info.dark",
};

/**
 * Line 2 of a versioned Data grid header (area-datasets G3, G5): the role
 * tag of a user column, then the stats line. A part with an action filters
 * the grid; anywhere else opens the stats popover.
 */
const HeaderLine2 = ({ col, api, datasetId, showColumnMenu, hideMenu }) => {
  const [anchor, setAnchor] = useState(null);
  const isUser = col?.originType === "OTHERS";
  // The generic stats line also calls queued and unstarted columns "Running".
  const waiting =
    col.originType === "run_prompt" &&
    ["NotStarted", "Queued"].includes(col.status);
  const line =
    statsLine(col?.stats, {
      status: waiting ? undefined : col?.status,
    }) ?? averagesLine(col);
  const role = col?.role ?? null;
  const hasStats = Boolean(col?.stats);
  const roleOpensMenu = !hasStats && !hideMenu && Boolean(showColumnMenu);

  const runAction = (action) => {
    if (action === "errors") {
      useDataGridViewStore.getState().patch(datasetId, { cellErrorOnly: true });
      return;
    }
    if (action === "sortWorst" || action === "sortBest") {
      const higher = col?.stats?.higher_is_better !== false;
      const asc = action === "sortWorst" ? higher : !higher;
      api?.applyColumnState({
        state: [{ colId: col.id, sort: asc ? "asc" : "desc" }],
        defaultState: { sort: null },
      });
      return;
    }
    if (action === "hide") {
      api?.setColumnsVisible([col.id], false);
      return;
    }
    const filter = statsActionFilter(action, col);
    if (filter) addColumnFilter(api, filter);
  };

  if (!isUser && !line) return null;
  return (
    <>
      <Box
        {...(hasStats
          ? {
              role: "button",
              tabIndex: -1,
              onClick: (e) => {
                e.stopPropagation();
                setAnchor(e.currentTarget);
              },
            }
          : {})}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          minWidth: 0,
          minHeight: 18,
          cursor: hasStats ? "pointer" : "inherit",
          borderRadius: 0.5,
          "&:hover .stats-text": hasStats ? { color: "text.primary" } : {},
        }}
      >
        {isUser && (
          <Typography
            component="span"
            {...(roleOpensMenu
              ? {
                  role: "button",
                  tabIndex: -1,
                  onClick: (e) => {
                    e.stopPropagation();
                    showColumnMenu(e.currentTarget);
                  },
                }
              : {})}
            sx={{
              typography: "s3",
              fontWeight: "fontWeightSemiBold",
              letterSpacing: "0.04em",
              px: 0.5,
              borderRadius: 0.5,
              flexShrink: 0,
              border: "1px solid",
              borderColor: "divider",
              color: role
                ? ROLE_TAG_COLOR[role] ?? "text.secondary"
                : "text.disabled",
              ...(roleOpensMenu && {
                cursor: "pointer",
                "&:hover": { borderColor: "text.secondary" },
              }),
            }}
          >
            {role ? ROLE_TAG[role] ?? role.toUpperCase() : "NO ROLE"}
          </Typography>
        )}
        {line && (
          <Box
            className="stats-text"
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.5,
              minWidth: 0,
              overflow: "hidden",
              color: "text.secondary",
              whiteSpace: "nowrap",
            }}
          >
            {line.parts.map((part, i) => (
              <React.Fragment key={part.text}>
                {i > 0 && (
                  <Typography
                    component="span"
                    typography="s3"
                    color="text.disabled"
                  >
                    ·
                  </Typography>
                )}
                <Typography
                  component="span"
                  typography="s3"
                  onClick={
                    part.action
                      ? (e) => {
                          e.stopPropagation();
                          runAction(part.action);
                        }
                      : undefined
                  }
                  sx={{
                    color: part.tone
                      ? part.tone === "warning"
                        ? "warning.dark"
                        : `${part.tone}.main`
                      : "inherit",
                    fontWeight: part.action ? 500 : 400,
                    fontVariantNumeric: "tabular-nums",
                    ...(part.action && {
                      cursor: "pointer",
                      "&:hover": { textDecoration: "underline" },
                    }),
                  }}
                >
                  {part.text}
                </Typography>
              </React.Fragment>
            ))}
            {line.progress != null && (
              <Box
                sx={{
                  width: 40,
                  height: 2,
                  borderRadius: 1,
                  bgcolor: "action.hover",
                  flexShrink: 0,
                }}
              >
                <Box
                  sx={{
                    width: `${Math.round(line.progress * 100)}%`,
                    height: "100%",
                    bgcolor: "primary.main",
                    borderRadius: 1,
                  }}
                />
              </Box>
            )}
          </Box>
        )}
      </Box>
      <ColumnStatsPopover
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        column={col}
        onAction={runAction}
      />
    </>
  );
};

HeaderLine2.propTypes = {
  col: PropTypes.object,
  api: PropTypes.any,
  datasetId: PropTypes.string,
  showColumnMenu: PropTypes.func,
  hideMenu: PropTypes.bool,
};

export const CustomDevelopDetailColumn = (props) => {
  const {
    displayName,
    showColumnMenu,
    col,
    hideMenu,
    eGridHeader,
    api,
    versioned,
    datasetId,
    column,
    progressSort,
    enableSorting,
  } = props;
  const refButton = useRef(null);
  const { shift, compact, style } = useStickyHeaderLabel(
    versioned ? api : null,
    column,
  );
  const [sortDir, setSortDir] = useState(() => column?.getSort?.() ?? null);

  useEffect(() => {
    setSortDir(column?.getSort?.() ?? null);
    if (!column?.addEventListener) return undefined;
    const onSortChanged = () => setSortDir(column.getSort?.() ?? null);
    column.addEventListener("sortChanged", onSortChanged);
    return () => column.removeEventListener?.("sortChanged", onSortChanged);
  }, [column]);

  useEffect(() => {
    eGridHeader.style.padding = "0px";
  }, [eGridHeader.style]);

  // The versioned grid sizes columns by type (G4); only the legacy grid
  // widens every column to fit its name.
  useEffect(() => {
    if (!versioned && api && col) {
      const minWidth = Math.max(displayName.length * 8 + 50, 250);
      props.api.setColumnWidths([{ key: col.id, newWidth: minWidth }]);
    }
  }, [api, col, displayName, props.api, versioned]);

  const onMenuClicked = (e) => {
    e?.stopPropagation?.();
    showColumnMenu(refButton?.current);
  };

  const canSort = Boolean(enableSorting && typeof progressSort === "function");
  const onHeaderSortClick = (e) => {
    if (!canSort) return;
    progressSort(Boolean(e?.shiftKey));
  };

  const renderSortIcon = () => {
    if (!sortDir) return null;
    return (
      <Iconify
        icon={
          sortDir === "asc"
            ? "solar:arrow-up-linear"
            : "solar:arrow-down-linear"
        }
        width={13}
        data-testid={`column-sort-${sortDir}`}
        sx={{ color: "primary.main", flexShrink: 0 }}
      />
    );
  };

  const iconStyle = {
    color: "text.secondary",
  };
  const emptyCount = Number(col?.stats?.empty_count);
  const totalCount = Number(col?.stats?.total);
  const headerTitle =
    totalCount > 0 && emptyCount / totalCount > 0.9
      ? `Empty in ${emptyCount} of ${totalCount} rows`
      : displayName;

  // Dataset column-type icons keep their original set (design-system exception,
  // agreed 2026-10-30); every other icon in this header is Solar.
  const renderIcon = () => {
    if (col.originType === "run_prompt") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_run_prompt.svg`}
          sx={{ width: 18, height: 18, color: "info.main" }}
        />
      );
    } else if (col.originType === "evaluation") {
      return (
        <EvalColumnStatusIcon
          col={col}
          defaultIcon="material-symbols:check-circle-outline"
        />
      );
    } else if (
      col.originType === "optimisation" ||
      col.originType === "optimisation_evaluation"
    ) {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_optimize.svg`}
          sx={{ width: 18, height: 18, color: "primary.main" }}
        />
      );
    } else if (col.originType === "annotation_label") {
      return <Iconify icon="jam:write" sx={iconStyle} />;
    } else if (col.originType === "vector_db") {
      return <Iconify icon="solar:widget-broken" sx={iconStyle} />;
    } else if (col.originType === "extracted_entities") {
      return <Iconify icon="material-symbols:chip-extraction" sx={iconStyle} />;
    } else if (col.originType === "extracted_json") {
      return <Iconify icon="solar:code-square-linear" sx={iconStyle} />;
    } else if (col.originType === "python_code") {
      return <Iconify icon="solar:code-linear" sx={iconStyle} />;
    } else if (col.originType === "classification") {
      return <Iconify icon="solar:tag-linear" sx={iconStyle} />;
    } else if (col.originType === "api_call") {
      return <Iconify icon="hugeicons:api" sx={iconStyle} />;
    } else if (col.originType === "conditional") {
      return <Iconify icon="hugeicons:node-add" sx={iconStyle} />;
    } else if (col.dataType === "text") {
      return <Iconify icon="material-symbols:notes" sx={iconStyle} />;
    } else if (col.dataType === "array") {
      return <Iconify icon="material-symbols:data-array" sx={iconStyle} />;
    } else if (col.dataType === "integer") {
      return <Iconify icon="material-symbols:tag" sx={iconStyle} />;
    } else if (col.dataType === "float") {
      return <Iconify icon="tabler:decimal" sx={iconStyle} />;
    } else if (col.dataType === "boolean") {
      return (
        <Iconify icon="material-symbols:toggle-on-outline" sx={iconStyle} />
      );
    } else if (col.dataType === "datetime") {
      return <Iconify icon="tabler:calendar" sx={iconStyle} />;
    } else if (col.dataType === "json") {
      return <Iconify icon="material-symbols:data-object" sx={iconStyle} />;
    } else if (col.dataType === "image") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_image.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "audio") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_audio.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "document") {
      return (
        <SvgColor
          src={`/assets/icons/files/ic_file_head.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "images") {
      return (
        <Iconify
          icon="material-symbols:art-track-outline"
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    }
  };

  const renderStatusIndicator = () => {
    const status = col?.status;
    if (!status) return null;

    if (datasetId && (col.originType ?? col.origin_type) === "run_prompt") {
      return renderPromptStatus(status);
    }

    const isQueued = status === "NotStarted";
    const isRunning =
      (RefreshStatus.includes(status) ||
        status === "Uploading" ||
        status === "Processing") &&
      !isQueued;
    // Backend column failures are written as StatusType.FAILED ("Failed");
    // keep accepting "error"/"Error" too.
    const normalizedStatus = String(status).toLowerCase();
    const isError =
      normalizedStatus === StatusTypes.ERROR || normalizedStatus === "failed";

    if (isQueued) {
      return (
        <Box
          data-testid="column-status-queued"
          sx={{ display: "flex", alignItems: "center", ml: 0.5 }}
        >
          <Iconify
            icon="material-symbols:schedule"
            sx={{ width: 14, height: 14, color: "text.disabled" }}
          />
        </Box>
      );
    }
    if (isRunning) {
      const runningTitle =
        status === "Uploading"
          ? "Uploading media for this column…"
          : "Processing this column…";
      return (
        <Tooltip title={runningTitle} arrow>
          <Box
            data-testid="column-status-running"
            sx={{ display: "flex", alignItems: "center", ml: 0.5 }}
          >
            <CircularProgress size={14} sx={{ color: "info.main" }} />
          </Box>
        </Tooltip>
      );
    }
    if (isError) {
      const originType = col?.originType ?? col?.origin_type;
      const errorTitle =
        originType === "OTHERS"
          ? "This column failed to process. Edit cells or re-import to fix."
          : "This column failed to run. Open the column menu to retry.";
      return (
        <Tooltip title={errorTitle} arrow>
          <Box
            data-testid="column-status-error"
            sx={{ display: "flex", alignItems: "center", ml: 0.5 }}
          >
            <Iconify
              icon="material-symbols:error-outline"
              sx={{ width: 14, height: 14, color: "error.main" }}
            />
          </Box>
        </Tooltip>
      );
    }
    return null;
  };

  const getBackgroundColor = (originType) => {
    if (
      originType === "evaluation" ||
      originType === "optimisation_evaluation"
    ) {
      return "var(--surface-highlight)";
    } else if (originType === "run_prompt") {
      return "status.info.bg";
    } else if (originType === "optimisation") {
      return "status.discovery.bg";
    } else if (originType === "annotation_label") {
      return "status.discovery.bg";
    }
    return "background.neutral";
  };

  const labelSortProps = canSort
    ? {
        role: "presentation",
        onClick: onHeaderSortClick,
      }
    : {};

  if (versioned) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          gap: 0.25,
          width: "100%",
          minWidth: 0,
          backgroundColor: getBackgroundColor(col?.originType),
          pl: 1,
          pr: 0.25,
          height: "100%",
          boxSizing: "border-box",
        }}
        style={style}
        data-label-shift={shift || undefined}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            minWidth: 0,
            height: 22,
          }}
        >
          <Box
            {...labelSortProps}
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "flex-start",
              flex: 1,
              gap: 0.5,
              minWidth: 0,
              textAlign: "left",
              cursor: canSort ? "pointer" : "default",
            }}
          >
            {!compact && (
              <Box
                sx={{
                  display: "flex",
                  flexShrink: 0,
                  "& svg, & span": { width: 16, height: 16 },
                }}
              >
                {renderIcon()}
              </Box>
            )}
            <CustomTooltip
              show
              title={headerTitle}
              placement="top"
              size="small"
              arrow
              enterDelay={600}
            >
              <Typography
                noWrap
                typography="s2"
                fontWeight="fontWeightMedium"
                color="text.primary"
                sx={{ minWidth: 0 }}
              >
                {displayName}
              </Typography>
            </CustomTooltip>
            {renderSortIcon()}
            {!compact && renderStatusIndicator()}
          </Box>
          {!hideMenu && !compact && (
            <IconButton
              size="small"
              ref={refButton}
              onClick={onMenuClicked}
              sx={{ p: 0.25, flexShrink: 0 }}
              aria-label={`${displayName} column menu`}
            >
              <Iconify icon="solar:menu-dots-vertical-linear" width={16} />
            </IconButton>
          )}
        </Box>
        {!compact && (
          <HeaderLine2
            col={col}
            api={api}
            datasetId={datasetId}
            showColumnMenu={showColumnMenu}
            hideMenu={hideMenu}
          />
        )}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
        backgroundColor: getBackgroundColor(col?.originType),
        paddingX: 1,
        height: "100%",
      }}
    >
      <Box
        {...labelSortProps}
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-start",
          flex: 1,
          gap: 0.5,
          minWidth: 0,
          textAlign: "left",
          cursor: canSort ? "pointer" : "default",
        }}
      >
        {renderIcon()}
        <Typography fontWeight={500} fontSize="11px" color={"text.secondary"}>
          {displayName}
        </Typography>
        {renderSortIcon()}
        {renderStatusIndicator()}
      </Box>
      {!hideMenu && (
        <IconButton size="small" ref={refButton} onClick={onMenuClicked}>
          <Iconify icon="solar:menu-dots-vertical-linear" />
        </IconButton>
      )}
    </Box>
  );
};

CustomDevelopDetailColumn.propTypes = {
  displayName: PropTypes.string.isRequired,
  eSort: PropTypes.object,
  eMenu: PropTypes.object,
  eFilterButton: PropTypes.object,
  eFilter: PropTypes.object,
  eSortOrder: PropTypes.object,
  eSortAsc: PropTypes.object,
  eSortDesc: PropTypes.object,
  eSortNone: PropTypes.object,
  eText: PropTypes.object,
  menuButtonRef: PropTypes.object,
  filterButtonRef: PropTypes.object,
  sortOrderRef: PropTypes.object,
  sortAscRef: PropTypes.object,
  sortDescRef: PropTypes.object,
  sortNoneRef: PropTypes.object,
  filterRef: PropTypes.object,
  showColumnMenu: PropTypes.func,
  col: PropTypes.object,
  hideMenu: PropTypes.bool,
  eGridHeader: PropTypes.any,
  api: PropTypes.any,
  progressSort: PropTypes.func,
  enableSorting: PropTypes.bool,
  column: PropTypes.object,
  versioned: PropTypes.bool,
  datasetId: PropTypes.string,
};

export default CustomDevelopDetailColumn;
