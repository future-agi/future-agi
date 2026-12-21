import React, { memo } from "react";
import PropTypes from "prop-types";
import { Box, Chip, Stack, Typography } from "@mui/material";
import BaseNode from "./BaseNode";
import {
  DEFAULT_CONDITIONAL_BRANCHES,
  NODE_TYPES,
} from "../../utils/constants";

const MAX_VISIBLE_BRANCHES = 3;

const ConditionalNode = ({ id, data, isConnectable, selected }) => {
  const rawBranches = Array.isArray(data?.config?.branches)
    ? data.config.branches
    : [];
  const branches =
    rawBranches.length > 0 ? rawBranches : DEFAULT_CONDITIONAL_BRANCHES;

  const visibleBranches = branches.slice(0, MAX_VISIBLE_BRANCHES);
  const hiddenCount = branches.length - visibleBranches.length;

  const content = (
    <Stack spacing={0.5} sx={{ width: "100%" }}>
      {visibleBranches.map((branch, idx) => {
        const label = branch.label || (idx === 0 ? "If" : `Else if ${idx}`);
        const ruleCount = Array.isArray(branch.conditions)
          ? branch.conditions.length
          : 0;
        const ruleText =
          ruleCount === 1 ? "1 rule" : `${ruleCount} rules`;

        return (
          <Box
            key={branch.id || idx}
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 0.75,
              px: 0.75,
              py: 0.25,
              borderRadius: 0.75,
              bgcolor: "status.success.bg",
              border: 1,
              borderColor: "status.success.border",
              minWidth: 0,
            }}
          >
            <Stack
              direction="row"
              spacing={0.5}
              alignItems="center"
              sx={{ minWidth: 0, flex: 1 }}
            >
              <Box
                component="span"
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: "50%",
                  bgcolor: "status.success.fg",
                  flexShrink: 0,
                }}
              />
              <Typography
                typography="s2_1"
                color="status.success.fg"
                fontWeight="fontWeightMedium"
                noWrap
              >
                {label}
              </Typography>
            </Stack>
            <Typography
              typography="s2_1"
              color="text.secondary"
              sx={{ flexShrink: 0 }}
            >
              {ruleText}
            </Typography>
          </Box>
        );
      })}

      {hiddenCount > 0 && (
        <Typography typography="s2_1" color="text.secondary" sx={{ px: 0.5 }}>
          +{hiddenCount} more {hiddenCount === 1 ? "branch" : "branches"}
        </Typography>
      )}

      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 0.75,
          px: 0.75,
          py: 0.25,
          borderRadius: 0.75,
          bgcolor: "status.neutral.bg",
          border: 1,
          borderStyle: "dashed",
          borderColor: "divider",
          minWidth: 0,
        }}
      >
        <Stack
          direction="row"
          spacing={0.5}
          alignItems="center"
          sx={{ minWidth: 0, flex: 1 }}
        >
          <Box
            component="span"
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: "status.neutral.fg",
              flexShrink: 0,
            }}
          />
          <Typography
            typography="s2_1"
            color="status.neutral.fg"
            fontWeight="fontWeightMedium"
            noWrap
          >
            Else
          </Typography>
        </Stack>
        <Chip
          label="Fallback"
          size="small"
          sx={{
            height: 18,
            bgcolor: "transparent",
            color: "text.secondary",
            "& .MuiChip-label": { px: 0.5 },
          }}
        />
      </Box>
    </Stack>
  );

  return (
    <BaseNode
      id={id}
      data={data}
      isConnectable={isConnectable}
      selected={selected}
      type={NODE_TYPES.CONDITIONAL}
      content={content}
    />
  );
};

ConditionalNode.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
};

export default memo(ConditionalNode);
