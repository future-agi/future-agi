import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// The Filter panel's Expression mode: the grid's expression filter lives
// here, beside Basic and Query, so Filter is the toolbar's one way in.
const ExpressionFilterTab = ({ expr, onEdit, onRemove }) => (
  <Stack spacing={1} data-testid="filter-expression-tab">
    {expr ? (
      <>
        <Typography sx={{ fontSize: 12, color: "text.secondary", px: 0.5 }}>
          Rows must match this expression
        </Typography>
        <Box
          component="code"
          sx={{
            display: "block",
            fontFamily: "monospace",
            fontSize: 13,
            px: 1,
            py: 0.75,
            borderRadius: 0.5,
            bgcolor: "action.hover",
            wordBreak: "break-word",
          }}
        >
          {expr}
        </Box>
      </>
    ) : (
      <Typography sx={{ fontSize: 12, color: "text.secondary", px: 0.5 }}>
        Keep the rows a formula over this dataset&apos;s columns is true for.
      </Typography>
    )}
    <Stack direction="row" justifyContent="flex-end" spacing={1}>
      {expr && (
        <Button size="small" onClick={onRemove}>
          Remove expression
        </Button>
      )}
      <Button
        size="small"
        variant="outlined"
        startIcon={<Iconify icon="mdi:code-parentheses" width={16} />}
        onClick={onEdit}
      >
        {expr ? "Edit expression" : "Write an expression"}
      </Button>
    </Stack>
  </Stack>
);

ExpressionFilterTab.propTypes = {
  expr: PropTypes.string,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};

export default ExpressionFilterTab;
