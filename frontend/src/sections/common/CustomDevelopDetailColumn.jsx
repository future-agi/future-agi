import {
  Box,
  CircularProgress,
  IconButton,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useRef, useEffect } from "react";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import {
  RefreshStatus,
  StatusTypes,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

import { evalColumnStatusTitle } from "./evalColumnStatusTitle";

export const CustomDevelopDetailColumn = (props) => {
  const { displayName, showColumnMenu, col, hideMenu, eGridHeader, api } =
    props;
  const refButton = useRef(null);

  useEffect(() => {
    eGridHeader.style.padding = "0px";
  }, [eGridHeader.style]);

  useEffect(() => {
    if (api && col) {
      const minWidth = Math.max(displayName.length * 8 + 50, 250);
      props.api.setColumnWidths([{ key: col.id, newWidth: minWidth }]);
    }
  }, [api, col, displayName, props.api]);

  const onMenuClicked = () => {
    showColumnMenu(refButton?.current);
  };

  const iconStyle = {
    color: "text.secondary",
  };

  // Dataset column-type icons keep their original set (design-system exception,
  // agreed 2026-10-30); every other icon in this header is Solar.
  const renderIcon = () => {
    if (col.originType === "run_prompt") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_run_prompt.svg`}
          sx={{ width: 20, height: 20, color: "info.main" }}
        />
      );
    } else if (col.originType === "evaluation") {
      const colStatus = (col?.status || "").toLowerCase();
      if (colStatus === "failed" || colStatus === "error") {
        const title = evalColumnStatusTitle("Failed", col?.metadata);
        return (
          <Tooltip title={title} arrow>
            <Box sx={{ display: "flex" }}>
              <Iconify
                icon="solar:danger-circle-linear"
                aria-label={title}
                sx={{ color: "error.main" }}
              />
            </Box>
          </Tooltip>
        );
      }
      if (
        colStatus === "partialcompleted" ||
        colStatus === "partial_completed"
      ) {
        const title = evalColumnStatusTitle(
          "Partially completed",
          col?.metadata,
        );
        return (
          <Tooltip title={title} arrow>
            <Box sx={{ display: "flex" }}>
              <Iconify
                icon="solar:danger-triangle-linear"
                aria-label={title}
                sx={{ color: "warning.main" }}
              />
            </Box>
          </Tooltip>
        );
      }
      return (
        <Iconify
          icon="material-symbols:check-circle-outline"
          sx={{ color: "info.success" }}
        />
      );
    } else if (
      col.originType === "optimisation" ||
      col.originType === "optimisation_evaluation"
    ) {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_optimize.svg`}
          sx={{ width: 20, height: 20, color: "primary.main" }}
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
          sx={{ width: 20, height: 20, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "audio") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_audio.svg`}
          sx={{ width: 20, height: 20, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "document") {
      return (
        <SvgColor
          src={`/assets/icons/files/ic_file_head.svg`}
          sx={{ width: 20, height: 20, color: "text.secondary" }}
        />
      );
    } else if (col.dataType === "images") {
      return (
        <Iconify
          icon="material-symbols:art-track-outline"
          sx={{ width: 20, height: 20, color: "text.secondary" }}
        />
      );
    }
  };

  const renderStatusIndicator = () => {
    const status = col?.status;
    if (!status) return null;

    const isQueued = status === "NotStarted";
    const isRunning = RefreshStatus.includes(status) && !isQueued;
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
            sx={{ width: 16, height: 16, color: "text.disabled" }}
          />
        </Box>
      );
    }
    if (isRunning) {
      return (
        <Box
          data-testid="column-status-running"
          sx={{ display: "flex", alignItems: "center", ml: 0.5 }}
        >
          <CircularProgress size={14} sx={{ color: "info.main" }} />
        </Box>
      );
    }
    if (isError) {
      return (
        <Tooltip title="This column failed to run. Open the column menu to retry.">
          <Box
            data-testid="column-status-error"
            sx={{ display: "flex", alignItems: "center", ml: 0.5 }}
          >
            <Iconify
              icon="material-symbols:error-outline"
              sx={{ width: 16, height: 16, color: "error.main" }}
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

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
        backgroundColor: getBackgroundColor(),
        paddingX: 1,
        height: "100%",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
        {renderIcon()}
        <Typography fontWeight={500} fontSize="12px" color={"text.secondary"}>
          {displayName}
        </Typography>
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
};

export default CustomDevelopDetailColumn;
