import { MenuItem, TextField } from "@mui/material";
import PropTypes from "prop-types";

// The list APIs filter on agent_type "voice" or "text"; the product names
// text agents Chat. "All agent types" sends no agent_type at all.
const OPTIONS = [
  { value: "", label: "All agent types" },
  { value: "voice", label: "Voice" },
  { value: "text", label: "Chat" },
];

/**
 * One-value agent type select for a list toolbar, beside the search box.
 * `value` is "" for every type, or the agent_type to send.
 *
 * @param {{
 *   value: string,
 *   onChange: (value: string) => void,
 * }} props
 */
export default function AgentTypeFilter({ value, onChange }) {
  return (
    <TextField
      select
      size="small"
      value={value}
      onChange={(event) => onChange(event.target.value)}
      SelectProps={{
        displayEmpty: true,
        SelectDisplayProps: { "aria-label": "Agent type" },
      }}
      sx={{
        minWidth: 160,
        // Same height as the list search box beside it.
        "& .MuiOutlinedInput-root": { height: "30px" },
      }}
    >
      {OPTIONS.map((option) => (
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
