import { Box, IconButton, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef } from "react";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useStickyHeaderLabel } from "./stickyHeaderLabel";

/** A compact header for columns whose values are mostly empty. */
const EmptyColumnHeader = ({
  api,
  column,
  eGridHeader,
  displayName,
  col,
  onExpand,
  showColumnMenu,
  hideMenu,
}) => {
  const menuButtonRef = useRef(null);
  const { compact, style } = useStickyHeaderLabel(api, column);
  useEffect(() => {
    if (eGridHeader) eGridHeader.style.padding = "0px";
  }, [eGridHeader]);
  const emptyCount = Number(col?.stats?.empty_count) || 0;
  const totalCount = Number(col?.stats?.total) || 0;
  const title = `${displayName} · ${emptyCount} of ${totalCount} empty · click to expand`;

  return (
    <CustomTooltip show title={title} placement="top" size="small" arrow>
      <Box
        role="button"
        tabIndex={0}
        aria-label={title}
        onClick={(event) => {
          event.stopPropagation();
          onExpand?.();
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            event.stopPropagation();
            onExpand?.();
          }
        }}
        style={style}
        sx={{
          boxSizing: "border-box",
          width: "100%",
          minWidth: 0,
          height: "100%",
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          justifyContent: "center",
          gap: 0.25,
          pl: 1,
          pr: 0.25,
          cursor: "pointer",
          overflow: "hidden",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            width: "100%",
            minWidth: 0,
            gap: 0.25,
          }}
        >
          <Typography
            component="span"
            typography="s2"
            sx={{
              fontWeight: 500,
              color: "text.primary",
              minWidth: 0,
              flex: 1,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {displayName}
          </Typography>
          {!hideMenu && !compact && showColumnMenu && (
            <IconButton
              size="small"
              ref={menuButtonRef}
              aria-label={`${displayName} column menu`}
              onClick={(event) => {
                event.stopPropagation();
                showColumnMenu(menuButtonRef.current);
              }}
              onKeyDown={(event) => event.stopPropagation()}
              sx={{ p: 0.25, flexShrink: 0 }}
            >
              <Iconify icon="solar:menu-dots-vertical-linear" width={14} />
            </IconButton>
          )}
        </Box>
        {!compact && (
          <Typography
            component="span"
            typography="s3"
            color="text.secondary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {`${emptyCount} of ${totalCount} empty`}
          </Typography>
        )}
      </Box>
    </CustomTooltip>
  );
};

EmptyColumnHeader.propTypes = {
  api: PropTypes.object,
  column: PropTypes.object,
  eGridHeader: PropTypes.object,
  displayName: PropTypes.string,
  col: PropTypes.object,
  onExpand: PropTypes.func,
  showColumnMenu: PropTypes.func,
  hideMenu: PropTypes.bool,
};

export default EmptyColumnHeader;
