import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import TextField from "@mui/material/TextField";

import {
  AGENT_TYPES,
  ENVIRONMENT_STATUSES,
  NO_OWNER,
  statusLabel,
  typeLabel,
} from "../lib/format";

const field = { minWidth: 160, flex: { xs: "1 1 100%", sm: "0 0 auto" } };

function Filter({ label, value, onChange, options }) {
  return (
    <TextField
      select
      size="small"
      label={label}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      SelectProps={{ native: true }}
      InputLabelProps={{ shrink: true }}
      sx={field}
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </TextField>
  );
}

Filter.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.array.isRequired,
};

/** Owner, Type and Status filters; their values live in the URL (AgentsListPage). */
export default function AgentFilters({ filters, owners, onChange }) {
  const ownerList = [...owners];
  if (
    filters.owner &&
    filters.owner !== "none" &&
    !ownerList.some((owner) => owner.value === filters.owner)
  )
    ownerList.push({ value: filters.owner, label: filters.owner });
  ownerList.sort((a, b) => a.label.localeCompare(b.label));
  return (
    <Box
      sx={{ display: "flex", flexWrap: "wrap", gap: 1.5 }}
      data-testid="agent-filters"
    >
      <Filter
        label="Owner"
        value={filters.owner || ""}
        onChange={(value) => onChange("owner", value)}
        options={[
          { value: "", label: "All owners" },
          { value: "none", label: NO_OWNER },
          ...ownerList,
        ]}
      />
      <Filter
        label="Type"
        value={filters.type || ""}
        onChange={(value) => onChange("type", value)}
        options={[
          { value: "", label: "All types" },
          ...AGENT_TYPES.map((type) => ({
            value: type,
            label: typeLabel(type),
          })),
        ]}
      />
      <Filter
        label="Status"
        value={filters.status || ""}
        onChange={(value) => onChange("status", value)}
        options={[
          { value: "", label: "All statuses" },
          ...ENVIRONMENT_STATUSES.map((status) => ({
            value: status,
            label: statusLabel(status),
          })),
        ]}
      />
    </Box>
  );
}

AgentFilters.propTypes = {
  filters: PropTypes.object.isRequired,
  owners: PropTypes.arrayOf(PropTypes.object).isRequired,
  onChange: PropTypes.func.isRequired,
};
