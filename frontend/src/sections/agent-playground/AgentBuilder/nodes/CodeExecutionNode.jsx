import React, { memo } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import BaseNode from "./BaseNode";
import { NODE_TYPES } from "../../utils/constants";

const LANGUAGE_META = {
  python: { label: "Python", color: "status.info.fg" },
  javascript: { label: "JavaScript", color: "status.warning.fg" },
};

function getCodePreview(code, maxLength = 34) {
  if (!code || typeof code !== "string") return "";
  const firstLine = code
    .split("\n")
    .map((line) => line.trim())
    .find(Boolean);
  if (!firstLine) return "";
  return firstLine.length > maxLength
    ? `${firstLine.slice(0, maxLength)}...`
    : firstLine;
}

const CodeExecutionNode = ({ id, data, isConnectable, selected }) => {
  const config = data?.config || {};
  const language = config.language || "python";
  const langMeta = LANGUAGE_META[language] || {
    label: language,
    color: "text.secondary",
  };
  const preview = getCodePreview(config.code);

  const content = (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.75,
        minWidth: 0,
      }}
    >
      <Box
        component="span"
        sx={{
          px: 0.75,
          py: 0.125,
          borderRadius: 0.75,
          border: 1,
          borderColor: langMeta.color,
          color: langMeta.color,
          typography: "s3",
          fontWeight: "fontWeightMedium",
          flexShrink: 0,
        }}
      >
        {langMeta.label}
      </Box>
      {preview && (
        <Typography
          typography="s2_1"
          color="text.secondary"
          noWrap
          title={preview}
          sx={{ minWidth: 0, flex: 1, fontFamily: "monospace" }}
        >
          {preview}
        </Typography>
      )}
    </Box>
  );

  return (
    <BaseNode
      id={id}
      data={data}
      isConnectable={isConnectable}
      selected={selected}
      type={NODE_TYPES.CODE_EXECUTION}
      content={content}
    />
  );
};

CodeExecutionNode.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
};

export default memo(CodeExecutionNode);
