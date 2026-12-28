import React from "react";
import PropTypes from "prop-types";
import { Autocomplete, Chip, TextField } from "@mui/material";

import { LABEL_ABOVE_STYLE } from "./labelAbove";

// The addresses a key may be used from. A pasted list is split into its
// addresses, and text left in the field counts when the field loses focus:
// saving must not drop an address the user can still read there.
export default function AllowedIpsField({
  value,
  onChange,
  error,
  disabled = false,
}) {
  return (
    <Autocomplete
      multiple
      freeSolo
      autoSelect
      disabled={disabled}
      readOnly={disabled}
      size="small"
      options={[]}
      value={value}
      onChange={(_, next) =>
        onChange(
          Array.from(
            new Set(
              next.flatMap((item) => item.split(/[\s,;]+/)).filter(Boolean),
            ),
          ),
        )
      }
      renderTags={(tags, getTagProps) =>
        tags.map((address, index) => (
          <Chip
            variant="outlined"
            label={address}
            size="small"
            {...getTagProps({ index })}
            key={address}
          />
        ))
      }
      renderInput={(params) => (
        <TextField
          {...params}
          label="Allowed IP addresses"
          placeholder={value.length ? "" : "e.g. 203.0.113.0/24"}
          error={Boolean(error)}
          helperText={
            error ||
            "Leave empty to allow calls from any address. Takes IPv4 and IPv6 addresses and CIDR ranges. Callers behind a proxy have the proxy's address, unless the gateway is set up to trust it."
          }
          InputLabelProps={{
            ...params.InputLabelProps,
            style: LABEL_ABOVE_STYLE,
          }}
        />
      )}
    />
  );
}

AllowedIpsField.propTypes = {
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
  error: PropTypes.string,
  disabled: PropTypes.bool,
};
