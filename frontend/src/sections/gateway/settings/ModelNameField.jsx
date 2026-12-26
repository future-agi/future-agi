import React from "react";
import PropTypes from "prop-types";
import { Autocomplete, TextField } from "@mui/material";

// A model picker: suggestions from the gateway's models, any name allowed. It
// holds the text alone and no value of its own, so nothing comes back after the
// text was taken. Enter takes the marked suggestion, or else hands the text on.
const ModelNameField = ({
  options,
  value,
  onChange,
  onEnter,
  fieldProps,
  ...rest
}) => (
  <Autocomplete
    {...rest}
    freeSolo
    options={options}
    value={null}
    inputValue={value}
    // Without an event it is the empty text of the start, not the person's.
    onInputChange={(event, text) => event && onChange(text)}
    renderInput={(params) => (
      <TextField
        {...params}
        size="small"
        {...fieldProps}
        onKeyDown={(event) => {
          const marked = event.target.getAttribute("aria-activedescendant");
          if (event.key !== "Enter" || marked) return;
          event.preventDefault();
          onEnter();
        }}
      />
    )}
  />
);

ModelNameField.propTypes = {
  options: PropTypes.array.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  onEnter: PropTypes.func.isRequired,
  fieldProps: PropTypes.object.isRequired,
};

export default ModelNameField;
