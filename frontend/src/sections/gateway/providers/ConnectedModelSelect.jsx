import React from "react";
import PropTypes from "prop-types";
import ListSubheader from "@mui/material/ListSubheader";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";

/**
 * A compact select over Connected Account models, with an optional "none"
 * choice first (value ""). `groups` comes from useConnectedAccountModels.
 */
export default function ConnectedModelSelect({
  value,
  onChange,
  groups,
  label = "Test with Connected Account",
  noneLabel = "None",
  emptyLabel = "No connected accounts yet",
  testId = "connected-model-select",
  sx,
}) {
  const list = Array.isArray(groups) ? groups : [];
  return (
    <TextField
      select
      size="small"
      label={label}
      value={value || ""}
      onChange={(e) => onChange?.(e.target.value)}
      sx={sx}
      inputProps={{ "data-testid": testId }}
      SelectProps={{ MenuProps: { sx: { maxHeight: 360 } } }}
    >
      <MenuItem value="" sx={{ typography: "s1" }}>
        {noneLabel}
      </MenuItem>
      {list.length === 0 && (
        <MenuItem value="__none" disabled sx={{ typography: "s1" }}>
          {emptyLabel}
        </MenuItem>
      )}
      {list.flatMap((g) => [
        <ListSubheader
          key={`h-${g.provider}`}
          sx={{ typography: "s3", lineHeight: "28px" }}
        >
          {g.providerLabel}
        </ListSubheader>,
        ...g.models.map((m) => (
          <MenuItem key={m.id} value={m.id} sx={{ typography: "s1" }}>
            {m.displayName}
          </MenuItem>
        )),
      ])}
    </TextField>
  );
}

ConnectedModelSelect.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  groups: PropTypes.array,
  label: PropTypes.string,
  noneLabel: PropTypes.string,
  emptyLabel: PropTypes.string,
  testId: PropTypes.string,
  sx: PropTypes.object,
};
