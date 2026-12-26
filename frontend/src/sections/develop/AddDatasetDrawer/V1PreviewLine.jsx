import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { fmtCount } from "src/sections/common/format/fmt";
import { versionedGridWritesOn } from "src/sections/develop-detail/DataTab/dataAccessGate";

/**
 * A blank grid and a task suite have no import source to preview (the imports
 * API refuses one), so the line is computed here from the form alone: rows x
 * columns and the roles the dataset will be created with. Creating it saves no
 * version (the first Save version is v1), so the line names no version at
 * creation and says which save becomes v1, where a save makes versions at all.
 */
const createLine = (name, spec) => {
  const columns = spec.columns ?? [];
  const count = spec.number_of_columns ?? columns.length;
  const roles = columns.map((c) => c.role).filter(Boolean);
  return `Creates "${String(name).trim()}" · ${fmtCount(
    spec.number_of_rows ?? 0,
    "row",
  )} · ${fmtCount(count, "column")}${roles.length ? ` · roles: ${roles.join(", ")}` : ""}${versionedGridWritesOn() ? " · your first save is v1" : ""}`;
};

/**
 * W3-7: the last line of the blank-grid and task-suite doors, from the same
 * spec create-dataset-manually creates with. `spec`: {columns?,
 * number_of_columns?, number_of_rows?}; `name`: the dataset name.
 */
const V1PreviewLine = ({
  name,
  spec,
  enabled = true,
  testId = "v1-preview",
}) =>
  enabled && String(name ?? "").trim() ? (
    <Typography typography="s3" color="text.secondary" data-testid={testId}>
      {createLine(name, spec ?? {})}
    </Typography>
  ) : null;

V1PreviewLine.propTypes = {
  name: PropTypes.string,
  spec: PropTypes.object,
  enabled: PropTypes.bool,
  testId: PropTypes.string,
};

export default V1PreviewLine;
