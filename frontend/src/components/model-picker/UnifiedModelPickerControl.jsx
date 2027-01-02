import React from "react";
import PropTypes from "prop-types";
import { Controller } from "react-hook-form";
import { Box, FormHelperText } from "@mui/material";
import UnifiedModelPicker from "./UnifiedModelPicker";

/**
 * React Hook Form wrapper around UnifiedModelPicker.
 */
export default function UnifiedModelPickerControl({
  name,
  control,
  onChange: onChangeProp,
  ...rest
}) {
  return (
    <Controller
      name={name}
      control={control}
      render={({ field, fieldState: { error } }) => (
        <Box sx={{ display: "flex", flexDirection: "column" }}>
          <UnifiedModelPicker
            {...rest}
            value={field.value ?? (rest.multiple ? [] : "")}
            onChange={(nextVal, option) => {
              field.onChange(nextVal);
              onChangeProp?.(nextVal, option);
            }}
          />
          {error?.message && (
            <FormHelperText error sx={{ ml: 0.5 }}>
              {error.message}
            </FormHelperText>
          )}
        </Box>
      )}
    />
  );
}

UnifiedModelPickerControl.propTypes = {
  name: PropTypes.string.isRequired,
  control: PropTypes.any.isRequired,
  onChange: PropTypes.func,
};
