import PropTypes from "prop-types";
import {
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useCustomProperties } from "../custom-properties/hooks/useCustomProperties";
import { LABEL_ABOVE_STYLE } from "./labelAbove";

export default function MetadataEnforcementField({
  value,
  onChange,
  disabled = false,
}) {
  const {
    data: properties = [],
    isError,
    isLoading,
  } = useCustomProperties({}, { meta: { errorHandled: true } });
  const required = properties.filter(
    (property) => property.required && !property.project,
  );
  return (
    <Stack spacing={1}>
      <TextField
        select
        fullWidth
        size="small"
        label="Request metadata enforcement"
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        helperText="Checks caller metadata against Custom Properties; start with Log only before rejecting requests."
        InputLabelProps={{ style: LABEL_ABOVE_STYLE }}
      >
        <MenuItem value="off">Off</MenuItem>
        <MenuItem value="log_only">Log only</MenuItem>
        <MenuItem value="reject">Reject invalid requests</MenuItem>
      </TextField>
      <Typography variant="caption" color="text.secondary">
        {isLoading ? (
          <Skeleton
            role="status"
            aria-label="Loading required properties"
            width="60%"
          />
        ) : isError ? (
          "Could not load required properties. Check Custom Properties before enabling enforcement."
        ) : required.length ? (
          `Required properties: ${required.map((property) => property.name).join(", ")}`
        ) : (
          "No required properties configured. Manage required fields in Custom Properties."
        )}
      </Typography>
    </Stack>
  );
}

MetadataEnforcementField.propTypes = {
  value: PropTypes.oneOf(["off", "log_only", "reject"]).isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
