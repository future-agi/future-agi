import { MenuItem, TextField } from "@mui/material";
import PropTypes from "prop-types";
import { dsSize } from "src/theme/ds-tokens";

// The list endpoints' agent_type values; "All agent types" sends nothing.
const AGENT_TYPE_OPTIONS = [
  { value: "", label: "All agent types" },
  { value: "voice", label: "Voice" },
  { value: "text", label: "Chat" },
];

const labelOf = (value) =>
  AGENT_TYPE_OPTIONS.find((option) => option.value === value)?.label;

// A plain one-value toolbar filter (design system: Select and search). It
// takes the shared 32px control height so it lines up with the search box and
// buttons beside it.
export default function AgentTypeFilter({ value, onChange }) {
  return (
    <TextField
      select
      size="small"
      value={value}
      onChange={(event) => onChange(event.target.value)}
      SelectProps={{
        displayEmpty: true,
        renderValue: labelOf,
        SelectDisplayProps: { "aria-label": "Agent type" },
      }}
      sx={{
        minWidth: 160,
        "& .MuiOutlinedInput-root": { height: dsSize.control.md },
        "& .MuiSelect-select": { py: 0 },
      }}
    >
      {AGENT_TYPE_OPTIONS.map((option) => (
        <MenuItem key={option.value} value={option.value}>
          {option.label}
        </MenuItem>
      ))}
    </TextField>
  );
}

AgentTypeFilter.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};
