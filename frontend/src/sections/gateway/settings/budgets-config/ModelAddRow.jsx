import React from "react";
import PropTypes from "prop-types";
import { Autocomplete, TextField } from "@mui/material";
import { AddEntryRow } from "./BudgetGrid";

// A model picker (suggestions from the gateway's models, any name allowed)
// with the same labelled field + outlined Add as every other add row.
const ModelAddRow = ({ options, value, onChange, onAdd, sx }) => (
  <AddEntryRow
    label="Model"
    placeholder="e.g. gpt-5-mini"
    value={value}
    onAdd={onAdd}
    sx={sx}
    renderField={(fieldProps, width) => (
      <Autocomplete
        freeSolo
        options={options}
        inputValue={value}
        // It empties its text without an event when it mounts: what was typed
        // before a change of tab stays.
        onInputChange={(e, val) => e && onChange(val)}
        onChange={(_, val) => {
          if (val) onChange(val);
        }}
        renderInput={(params) => <TextField {...params} {...fieldProps} />}
        sx={{ width }}
      />
    )}
  />
);

ModelAddRow.propTypes = {
  options: PropTypes.array.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
  sx: PropTypes.object,
};

export default ModelAddRow;
