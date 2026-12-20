import { InputAdornment, TextField } from "@mui/material";
import React from "react";
import Iconify from "../iconify";
import { useStockDensity } from "src/theme/stock-density";
import PropTypes from "prop-types";

/**
 * Other props go to the MUI TextField.
 * @param {{
 *   searchQuery?: string,
 *   onChange?: import("react").ChangeEventHandler<HTMLInputElement>,
 *   sx?: object,
 *   InputProps?: object,
 *   [key: string]: any,
 * }} props
 */
const FormSearchField = ({
  searchQuery,
  onChange,
  sx,
  InputProps = {},
  ...rest
}) => {
  const stockDensity = useStockDensity();
  const defaultInputProps = {
    startAdornment: (
      <InputAdornment position="start">
        <Iconify
          icon="solar:magnifer-linear"
          width={stockDensity ? 16 : 14}
          sx={{ color: "text.secondary" }}
        />
      </InputAdornment>
    ),
  };

  // Merge InputProps, allowing custom InputProps to override defaults
  const mergedInputProps = {
    ...defaultInputProps,
    ...InputProps,
  };

  return (
    <TextField
      size="small"
      placeholder="Search"
      value={searchQuery}
      onChange={onChange}
      sx={sx}
      InputProps={mergedInputProps}
      {...rest}
    />
  );
};

FormSearchField.propTypes = {
  searchQuery: PropTypes.string,
  onChange: PropTypes.func,
  sx: PropTypes.object,
  InputProps: PropTypes.object,
};

export default FormSearchField;
