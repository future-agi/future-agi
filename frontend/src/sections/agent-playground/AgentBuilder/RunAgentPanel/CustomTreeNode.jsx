import * as React from "react";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { Stack, IconButton } from "@mui/material";
import PropTypes from "prop-types";
import SvgColor from "src/components/svg-color";
import { getNodeConfig } from "./common";
import { formatMs } from "src/utils/utils";
import Iconify from "src/components/iconify";

const NodeMetric = ({ icon, value }) => {
  if (value == null) return null; // not reported; a real 0 still shows
  return (
    <Box
      component="span"
      sx={{ display: "flex", alignItems: "center", gap: 0.5 }}
    >
      <SvgColor
        sx={{ height: 12, width: 12, bgcolor: "text.disabled" }}
        src={icon}
      />
      <Typography color="text.disabled" typography={"s3"}>{value}</Typography>
    </Box>
  );
};

NodeMetric.propTypes = {
  icon: PropTypes.string.isRequired,
  value: PropTypes.string,
};

/**
 * Custom TreeNode component that matches the existing MUI-based UI
 * @param {{
 *   node: import("../../../../TreeView/types").TreeNodeData;
 *   depth: number;
 *   isSelected: boolean;
 *   isExpanded: boolean;
 *   hasChildren: boolean;
 *   onSelect: () => void;
 *   onToggle: (e: React.MouseEvent) => void;
 * }} props
 */
export const CustomTreeNode = ({
  node,
  depth,
  isSelected,
  isExpanded,
  hasChildren,
  onSelect,
  onToggle,
}) => {
  const { type, name, duration, cost, tokens } = node || {};
  const config = getNodeConfig(type) || {};

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "flex-start",
        flexGrow: 1,
        minWidth: 0,
        gap: 2,
        padding: "8px 16px",
        margin: "4px 0",
        marginLeft: `${depth * 40}px`,
        border: "1px solid",
        borderColor: isSelected ? "status.success.solid" : "transparent",
        borderRadius: "4px",
        backgroundColor: isSelected ? "status.success.bg" : "transparent",
        cursor: "pointer",
        transition: "background-color 0.2s ease",
        "&:hover": {
          backgroundColor: isSelected ? "status.success.bg" : "action.hover",
        },
      }}
      onClick={(e) => {
        e.stopPropagation();
        onSelect();
      }}
      role="button"
      tabIndex={0}
      aria-current={isSelected ? "true" : undefined}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return; // e.g. the expand button
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect();
        }
      }}
    >
      {/* Node Icon */}
      <Box
        sx={{
          width: 20,
          height: 20,
          borderRadius: "4px",
          backgroundColor: "background.paper",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          border: "1px solid",
          borderColor: "divider",
          zIndex: 1,
        }}
      >
        <SvgColor
          src={config.iconSrc}
          sx={{
            width: 16,
            height: 16,
            bgcolor: config.color,
          }}
        />
      </Box>

      {/* Node Name and Metadata */}
      <Stack gap={0} sx={{ flex: 1, minWidth: 0 }}>
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            alignItems: "flex-start",
            gap: 1,
            width: "100%",
          }}
        >
          <Typography
            typography={"s2_1"}
            fontWeight={"fontWeightMedium"}
            color={"text.primary"}
          >
            {name}
          </Typography>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1.5,
              flexShrink: 0,
            }}
          >
            {/* Duration */}
            <Box
              component="span"
              sx={{
                display: "flex",
                flexDirection: "row",
                alignItems: "center",
                gap: 0.5,
              }}
            >
              <SvgColor
                sx={{
                  height: 12,
                  width: 12,
                  bgcolor: "text.disabled",
                }}
                src="/assets/icons/navbar/ic_new_clock.svg"
              />
              <Typography color="text.disabled" typography={"s3"}>
                {formatMs(duration)}
              </Typography>
            </Box>
            {/* Tokens */}
            <NodeMetric
              icon="/assets/icons/ic_tokens.svg"
              value={tokens?.toLocaleString()}
            />

            {/* Cost */}
            <NodeMetric
              icon="/assets/icons/components/ic_cost.svg"
              value={cost == null ? null : Number(cost).toFixed(4)}
            />
          </Box>
        </Box>
      </Stack>

      {/* Expand/Collapse Button */}
      {hasChildren && (
        <IconButton
          size="small"
          onClick={(e) => {
            e.stopPropagation();
            onToggle(e);
          }}
          sx={{ flexShrink: 0 }}
        >
          <Iconify
            icon={
              isExpanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={20}
            color="text.secondary"
          />
        </IconButton>
      )}
    </Box>
  );
};

CustomTreeNode.propTypes = {
  node: PropTypes.object.isRequired,
  depth: PropTypes.number.isRequired,
  isSelected: PropTypes.bool.isRequired,
  isExpanded: PropTypes.bool.isRequired,
  hasChildren: PropTypes.bool.isRequired,
  onSelect: PropTypes.func.isRequired,
  onToggle: PropTypes.func.isRequired,
};
