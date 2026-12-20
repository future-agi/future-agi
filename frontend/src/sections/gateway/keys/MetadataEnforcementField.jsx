import PropTypes from "prop-types";
import { MenuItem, Stack, TextField, Typography } from "@mui/material";
import { useCustomProperties } from "../custom-properties/hooks/useCustomProperties";

export default function MetadataEnforcementField({ value, onChange }) {
  const { data: properties = [], isError } = useCustomProperties();
  const required = properties.filter((property) => property.required);
  return (
    <Stack spacing={1}>
      <TextField
        select
        fullWidth
        size="small"
        label="Request metadata enforcement"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        helperText="Validates caller metadata against your Custom Properties. Start with Log only to identify missing tags before rejecting requests."
      >
        <MenuItem value="off">Off</MenuItem>
        <MenuItem value="log_only">Log only</MenuItem>
        <MenuItem value="reject">Reject invalid requests</MenuItem>
      </TextField>
      <Typography variant="caption" color="text.secondary">
        {isError
          ? "Could not load required properties. Check Custom Properties before enabling enforcement."
          : required.length
            ? `Required properties: ${required.map((property) => property.name).join(", ")}`
            : "No required properties configured. Manage required fields in Custom Properties."}
      </Typography>
    </Stack>
  );
}

MetadataEnforcementField.propTypes = {
  value: PropTypes.oneOf(["off", "log_only", "reject"]).isRequired,
  onChange: PropTypes.func.isRequired,
};
