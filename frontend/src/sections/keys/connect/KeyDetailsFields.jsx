import PropTypes from "prop-types";
import { MenuItem, Stack, TextField } from "@mui/material";
import { DatePicker } from "@mui/x-date-pickers/DatePicker";
import { startOfDay } from "date-fns";
import { KEY_ACCESS } from "../view/keyScopes";

/** Name, optional expiry and access: the same three for every kind of key. */
export default function KeyDetailsFields({
  value,
  onChange,
  nameTaken,
  expiryInvalid,
  disabled,
}) {
  const access = KEY_ACCESS.find((option) => option.value === value.access);
  return (
    <Stack spacing={2}>
      <TextField
        label="Key name"
        value={value.name}
        onChange={(event) => onChange({ name: event.target.value })}
        placeholder="e.g. Staging server"
        error={nameTaken}
        helperText={
          nameTaken &&
          "A key with this name already exists. Choose another name."
        }
        FormHelperTextProps={{ role: "alert" }}
        autoFocus
        required
        fullWidth
        size="small"
        disabled={disabled}
      />
      <DatePicker
        label="Expires on (optional)"
        value={value.expiry}
        onChange={(expiry) => onChange({ expiry })}
        minDate={startOfDay(new Date())}
        disablePast
        disabled={disabled}
        slotProps={{
          field: { clearable: true },
          textField: {
            size: "small",
            fullWidth: true,
            error: expiryInvalid,
            helperText: expiryInvalid
              ? "Choose today or a later date."
              : "Valid through the end of this day. Leave empty for no expiry.",
          },
        }}
      />
      <TextField
        select
        label="Access"
        value={value.access}
        onChange={(event) => onChange({ access: event.target.value })}
        helperText={access?.help || "Acts as you, with everything you can do."}
        fullWidth
        size="small"
        disabled={disabled}
      >
        {KEY_ACCESS.map((option) => (
          <MenuItem key={option.value} value={option.value}>
            {option.label}
          </MenuItem>
        ))}
      </TextField>
    </Stack>
  );
}

KeyDetailsFields.propTypes = {
  value: PropTypes.shape({
    name: PropTypes.string,
    expiry: PropTypes.instanceOf(Date),
    access: PropTypes.string,
  }).isRequired,
  onChange: PropTypes.func.isRequired,
  nameTaken: PropTypes.bool,
  expiryInvalid: PropTypes.bool,
  disabled: PropTypes.bool,
};
