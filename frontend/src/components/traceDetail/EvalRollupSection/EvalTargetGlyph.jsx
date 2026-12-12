import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

import { getEvalTargetGlyph } from "src/sections/projects/LLMTracing/evalGlyph";

const EvalTargetGlyph = ({ targetType, variant = "glyph" }) => {
  const glyph = getEvalTargetGlyph(targetType);
  if (!glyph) return null;

  const target = targetType === "span" ? "Span" : "Trace";
  if (variant === "word") {
    return (
      <Typography
        component="span"
        variant="s3"
        color="text.secondary"
        sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
      >
        {`${target} eval`}
      </Typography>
    );
  }

  const label = `${target} evaluation`;
  return (
    <Box
      component="span"
      aria-label={label}
      title={label}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        minWidth: 16,
        height: 16,
        borderRadius: "4px",
        bgcolor: "action.selected",
        color: "text.secondary",
        typography: "s2",
        fontWeight: 500,
        lineHeight: 1,
      }}
    >
      {glyph}
    </Box>
  );
};

EvalTargetGlyph.propTypes = {
  targetType: PropTypes.string,
  variant: PropTypes.oneOf(["glyph", "word"]),
};

export default EvalTargetGlyph;
