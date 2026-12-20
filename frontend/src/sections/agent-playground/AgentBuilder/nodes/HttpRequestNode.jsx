import React, { memo } from "react";
import PropTypes from "prop-types";
import { Box, Chip, Typography } from "@mui/material";
import BaseNode from "./BaseNode";
import { NODE_TYPES } from "../../utils/constants";

const METHOD_COLORS = {
  GET: "status.success.fg",
  POST: "status.info.fg",
  PUT: "status.warning.fg",
  PATCH: "status.warning.fg",
  DELETE: "status.danger.fg",
};

function truncateUrl(url, maxLength = 32) {
  if (!url) return "";
  return url.length > maxLength ? `${url.slice(0, maxLength)}...` : url;
}

const HttpRequestNode = ({ id, data, isConnectable, selected }) => {
  const config = data?.config || {};
  const method = config.method || "GET";
  const url = config.url || "";

  const content = url ? (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.75,
        minWidth: 0,
      }}
    >
      <Chip
        label={method}
        size="small"
        sx={{
          height: 18,
          fontSize: 10,
          fontWeight: "fontWeightBold",
          bgcolor: "transparent",
          border: 1,
          borderColor: "currentColor",
          color: METHOD_COLORS[method] || "text.secondary",
          "& .MuiChip-label": { px: 0.75 },
        }}
      />
      <Typography
        typography="s2_1"
        color="text.secondary"
        noWrap
        title={url}
        sx={{ minWidth: 0, flex: 1 }}
      >
        {truncateUrl(url)}
      </Typography>
    </Box>
  ) : null;

  return (
    <BaseNode
      id={id}
      data={data}
      isConnectable={isConnectable}
      selected={selected}
      type={NODE_TYPES.HTTP_REQUEST}
      content={content}
    />
  );
};

HttpRequestNode.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
};

export default memo(HttpRequestNode);
