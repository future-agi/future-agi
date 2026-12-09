import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { MenuItem, TextField } from "@mui/material";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import { ALL_ENVIRONMENTS, useObserveEnvironment } from "./observeEnvironment";

const ALL_LABEL = "All environments";

const optionValue = (option) =>
  option && typeof option === "object" && "value" in option
    ? option.value
    : option;

/**
 * Project-wide environment picker for the Observe header. Its options are the
 * project's distinct `environment` values; the pick narrows traces, sessions,
 * users and charts (see observeEnvironment.js).
 */
export default function EnvironmentPicker({ projectId }) {
  const [environment, setEnvironment] = useObserveEnvironment();
  const { data } = useDashboardFilterValues({
    metricName: "environment",
    metricType: "system_metric",
    projectIds: projectId ? [projectId] : [],
    enabled: Boolean(projectId),
  });
  const options = useMemo(() => {
    const seen = new Set();
    (data?.pages || []).forEach((page) =>
      (page?.values || []).forEach((option) => {
        const value = optionValue(option);
        if (value !== null && value !== undefined && value !== "") {
          seen.add(String(value));
        }
      }),
    );
    // A picked environment stays listed even before (or without) a read.
    if (environment) seen.add(environment);
    return [...seen].sort((a, b) => a.localeCompare(b));
  }, [data, environment]);

  return (
    <TextField
      select
      size="small"
      label="Environment"
      value={environment || ALL_ENVIRONMENTS}
      onChange={(event) => setEnvironment(event.target.value)}
      SelectProps={{ displayEmpty: true }}
      InputLabelProps={{ shrink: true }}
      sx={{ minWidth: 160, "& .MuiInputBase-root": { fontSize: 13 } }}
    >
      <MenuItem value={ALL_ENVIRONMENTS}>{ALL_LABEL}</MenuItem>
      {options.map((value) => (
        <MenuItem key={value} value={value}>
          {value}
        </MenuItem>
      ))}
    </TextField>
  );
}

EnvironmentPicker.propTypes = {
  projectId: PropTypes.string,
};
