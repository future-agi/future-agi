import React from "react";
import PropTypes from "prop-types";
import { Autocomplete, Chip, TextField } from "@mui/material";

import { addTypedOnBlur } from "../components/addTypedOnBlur";
import { useKeyProviderOptions } from "./hooks/useKeyProviderOptions";
import { LABEL_ABOVE_STYLE } from "./labelAbove";

// A key's "Allowed providers": the org's providers and, when credits are
// enabled for the organization and offered by the deployment, Future AGI
// credits, or any provider id typed in. Rendered
// inside an open dialog only, so its queries run when it is shown.
const AllowedProvidersField = ({
  value,
  onChange,
  gatewayId,
  label = "Allowed providers",
  disabled = false,
}) => {
  const { options, labelFor } = useKeyProviderOptions(gatewayId);
  const change = (next) =>
    onChange(
      Array.from(
        new Set(next.map((item) => String(item).trim()).filter(Boolean)),
      ),
    );
  return (
    <Autocomplete
      multiple
      freeSolo
      disabled={disabled}
      readOnly={disabled}
      disableCloseOnSelect
      clearOnBlur
      size="small"
      options={options}
      getOptionLabel={labelFor}
      value={value}
      onChange={(_, next) => change(next)}
      onBlur={addTypedOnBlur((typed) => change([...value, typed]))}
      renderTags={(tags, getTagProps) =>
        tags.map((option, index) => (
          <Chip
            variant="outlined"
            label={labelFor(option)}
            size="small"
            {...getTagProps({ index })}
            key={option}
          />
        ))
      }
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          placeholder="Pick or type a provider"
          helperText="Press Enter or leave the field to add a typed ID. Supports * wildcards and leading - to exclude. Leave empty to allow all providers."
          InputLabelProps={{
            ...params.InputLabelProps,
            style: LABEL_ABOVE_STYLE,
          }}
        />
      )}
    />
  );
};

AllowedProvidersField.propTypes = {
  gatewayId: PropTypes.string,
  label: PropTypes.string,
  disabled: PropTypes.bool,
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
};

export default AllowedProvidersField;
