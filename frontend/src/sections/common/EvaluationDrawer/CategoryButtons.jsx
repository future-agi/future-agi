import { Box, Button } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import { hasCategory } from "src/sections/evals/components/tagUtils";
import { EVAL_TAGS } from "src/sections/evals/constant";

// The evaluation categories as buttons. One is selected by any tag it covers,
// so an evaluator saved with an older tag (RED_TEAMING) shows its category.
const CategoryButtons = ({ tags, onToggle, disabled }) => (
  <Box display="flex" flexWrap="wrap" gap={1}>
    {EVAL_TAGS.map((category) => {
      const isSelected = hasCategory(tags, category);
      return (
        <Button
          key={category.value}
          size="small"
          disabled={disabled}
          aria-pressed={isSelected}
          onClick={() => onToggle(category)}
          startIcon={<Iconify icon={category.icon} width={14} />}
          sx={{
            color: isSelected ? "primary.main" : "text.primary",
            backgroundColor: isSelected ? "action.hover" : "transparent",
            border: "1px solid",
            fontSize: "11px",
            fontWeight: 500,
            px: 1,
            borderColor: isSelected ? "primary.lighter" : "divider",
            borderRadius: "4px",
            "&:hover": {
              backgroundColor: isSelected ? "action.selected" : "action.hover",
            },
          }}
        >
          {category.label}
        </Button>
      );
    })}
  </Box>
);

CategoryButtons.propTypes = {
  tags: PropTypes.arrayOf(PropTypes.string),
  onToggle: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

export default CategoryButtons;
