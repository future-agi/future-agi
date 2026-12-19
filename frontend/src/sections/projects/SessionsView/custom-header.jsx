import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { Box, IconButton, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";

const CustomHeader = (props) => {
  const { displayName, showColumnMenu, column, progressSort } = props;
  const refButton = useRef(null);
  // Clicking the header text sorts (asc → desc → none), like the
  // column menu; the arrow and aria-sort follow the column's sort.
  const sortable = Boolean(column?.getColDef?.()?.sortable);
  const [sort, setSort] = useState(column?.getSort?.() ?? null);
  useEffect(() => {
    if (!column?.addEventListener) return undefined;
    const onSort = () => setSort(column.getSort?.() ?? null);
    column.addEventListener("sortChanged", onSort);
    return () => column.removeEventListener?.("sortChanged", onSort);
  }, [column]);
  const scheduleIconItems = ["Start Time", "Latency", "End Time", "Duration"];
  const isScheduleIcon = scheduleIconItems.includes(displayName);
  const renderIcon = () => {
    if (
      props?.group ||
      (props?.column?.colDef?.context?.col ?? props?.column?.colDef?.col)
        ?.groupBy === "Evaluation Metrics"
    ) {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify icon="solar:check-circle-linear" color="status.success.fg" />
        </Box>
      );
    } else if (props?.displayName === "Node Type") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify icon="solar:graph-linear" color="text.secondary" />
        </Box>
      );
    } else if (props?.displayName === "User Email") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify icon="solar:letter-linear" color="text.primary" />
        </Box>
      );
    } else if (props?.displayName === "User Phone Number") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify icon="solar:phone-linear" color="text.primary" />
        </Box>
      );
    } else if (isScheduleIcon) {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify
            icon="solar:clock-circle-linear"
            width="14px"
            height="14px"
            color="text.secondary"
          />
        </Box>
      );
    } else if (props?.displayName === "Total Tokens") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify
            icon="solar:dollar-minimalistic-linear"
            color="text.disabled"
          />
        </Box>
      );
    } else if (props?.displayName === "Total Cost") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <SvgColor
            // @ts-ignore
            src={`/assets/icons/components/ic_cost.svg`}
            sx={{ width: 14, height: 14 }}
          />
        </Box>
      );
    } else if (props?.displayName === "Total Traces") {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
          }}
        >
          <Iconify icon="solar:folder-tree-linear" color="text.disabled" />
        </Box>
      );
    }
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
        }}
      >
        <SvgColor
          src="/assets/icons/ic_col_header.svg"
          sx={{
            height: 18,
            width: 18,
          }}
        />
      </Box>
    );
  };

  const handleMenuClick = () => {
    if (showColumnMenu) {
      showColumnMenu(refButton.current);
    }
  };

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
      }}
    >
      <Box
        role={sortable ? "button" : undefined}
        tabIndex={sortable ? 0 : undefined}
        aria-sort={
          sort === "asc" ? "ascending" : sort === "desc" ? "descending" : "none"
        }
        title={sortable ? `Sort by ${displayName}` : undefined}
        onClick={(e) => sortable && progressSort?.(e.shiftKey)}
        onKeyDown={(e) => {
          if (sortable && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            progressSort?.(e.shiftKey);
          }
        }}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          minWidth: 0,
          cursor: sortable ? "pointer" : "default",
          "&:hover .sort-hint": { opacity: 1 },
        }}
      >
        {renderIcon()}
        <Typography
          variant="s1"
          fontWeight={"fontWeightMedium"}
          color={sort ? "text.primary" : "text.secondary"}
          noWrap
        >
          {displayName}
        </Typography>
        {sortable && (
          <Iconify
            className="sort-hint"
            icon={
              sort === "asc"
                ? "solar:arrow-up-linear"
                : "solar:arrow-down-linear"
            }
            width={13}
            sx={{
              color: sort ? "primary.main" : "text.disabled",
              opacity: sort ? 1 : 0,
              transition: "opacity 120ms",
              flexShrink: 0,
            }}
          />
        )}
      </Box>
      <IconButton
        size="small"
        ref={refButton}
        onClick={handleMenuClick}
        aria-label={`Show menu for ${displayName} column`}
        title={`Column menu for ${displayName}`}
      >
        <Iconify icon="solar:menu-dots-vertical-linear" />
      </IconButton>
    </Box>
  );
};

// Validate Props
CustomHeader.propTypes = {
  displayName: PropTypes.string.isRequired,
  column: PropTypes.object.isRequired,
  api: PropTypes.object.isRequired,
  menuIcon: PropTypes.string,
  dataType: PropTypes.string,
  group: PropTypes.bool,
  showColumnMenu: PropTypes.func.isRequired,
  progressSort: PropTypes.func,
};

export default CustomHeader;
