import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { GATEWAY_MONO } from "../../utils/fonts";

import { belowZero, priceHint } from "../valueProblems";
import { gridSx } from "./constants";

// The theme puts a field's label above its box (16px label + 6px gap); an Add
// button beside a labelled field drops by the same amount to line up.
const LABEL_OFFSET = "22px";

// Rows scroll sideways inside the dialog on a narrow screen instead of
// squeezing the fields.
export const GridScroller = ({ children }) => (
  <Box sx={{ overflowX: "auto", pb: 0.5 }}>{children}</Box>
);
GridScroller.propTypes = { children: PropTypes.node };

export const ColumnHeader = ({ columns, labels }) => (
  <Box
    aria-hidden
    sx={{
      ...gridSx(columns),
      py: 0.5,
      borderBottom: "1px solid",
      borderColor: "divider",
    }}
  >
    {labels.map((label, i) => (
      <Typography
        // eslint-disable-next-line react/no-array-index-key
        key={i}
        typography="s3"
        fontWeight={500}
        color="text.secondary"
        noWrap
      >
        {label}
      </Typography>
    ))}
  </Box>
);
ColumnHeader.propTypes = {
  columns: PropTypes.string.isRequired,
  labels: PropTypes.arrayOf(PropTypes.string).isRequired,
};

// A long name ellipsizes; the tooltip shows all of it.
export const NameCell = ({ name, indent = false, mono = false, children }) => (
  <Box sx={{ minWidth: 0, pl: indent ? 2 : 0 }}>
    <Tooltip title={name} placement="top-start" enterDelay={400}>
      <Typography
        typography="s1"
        color="text.primary"
        noWrap
        sx={mono ? { fontFamily: GATEWAY_MONO } : undefined}
      >
        {name}
      </Typography>
    </Tooltip>
    {children}
  </Box>
);
NameCell.propTypes = {
  name: PropTypes.string.isRequired,
  indent: PropTypes.bool,
  mono: PropTypes.bool,
  children: PropTypes.node,
};

export const LimitField = ({
  value,
  onChange,
  label = "Limit (USD)",
  placeholder,
}) => (
  <TextField
    size="small"
    type="number"
    value={value}
    error={belowZero(value)}
    helperText={priceHint(value)}
    placeholder={placeholder}
    onChange={onChange}
    fullWidth
    inputProps={{ step: 0.01, min: 0, "aria-label": label }}
  />
);
LimitField.propTypes = {
  value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onChange: PropTypes.func.isRequired,
  label: PropTypes.string,
  placeholder: PropTypes.string,
};

export const RemoveButton = ({ label, onClick }) => (
  <IconButton
    size="small"
    aria-label={label}
    onClick={onClick}
    sx={{ color: "text.secondary" }}
  >
    <Icon icon="solar:trash-bin-trash-linear" width={16} />
  </IconButton>
);
RemoveButton.propTypes = {
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
};

// Labelled field + outlined Add; Enter adds too. `renderField` lets a caller
// swap in an Autocomplete; it receives the TextField props to spread.
export const AddEntryRow = ({
  label,
  placeholder,
  value,
  onChange,
  onAdd,
  error,
  width = 240,
  renderField,
  sx,
}) => {
  const fieldProps = {
    size: "small",
    label,
    placeholder,
    error: Boolean(error),
    helperText: error || undefined,
    onKeyDown: (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        onAdd();
      }
    },
  };
  return (
    <Stack direction="row" spacing={1} alignItems="flex-start" sx={sx}>
      {renderField ? (
        renderField(fieldProps, width)
      ) : (
        <TextField
          {...fieldProps}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          sx={{ width }}
        />
      )}
      <Button
        size="small"
        variant="outlined"
        onClick={onAdd}
        disabled={!value.trim()}
        sx={{ mt: LABEL_OFFSET }}
      >
        Add
      </Button>
    </Stack>
  );
};
AddEntryRow.propTypes = {
  label: PropTypes.string.isRequired,
  placeholder: PropTypes.string,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func,
  onAdd: PropTypes.func.isRequired,
  error: PropTypes.string,
  width: PropTypes.number,
  renderField: PropTypes.func,
  sx: PropTypes.object,
};
