import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { IMPORTS_PATH } from "src/sections/common/AddData/mappingModel";
import { fmtCount } from "src/sections/common/format/fmt";
import { isRealBackend } from "src/sections/develop/realBackendCaps";
import { v1LineText } from "./v1Line";

/**
 * A blank grid has no import source to preview (the imports API refuses it),
 * so its line is computed here from the form alone: rows x columns and the
 * roles the dataset will be created with. Creating a blank grid saves no
 * version (the first Save version is v1), so the line names no version at
 * creation and says which save becomes v1.
 */
const blankGridLine = (name, spec) => {
  const columns = spec.columns ?? [];
  const count = spec.number_of_columns ?? columns.length;
  const roles = columns.map((c) => c.role).filter(Boolean);
  return `Creates "${String(name).trim()}" · ${fmtCount(
    spec.number_of_rows ?? 0,
    "row",
  )} · ${fmtCount(count, "column")}${roles.length ? ` · roles: ${roles.join(", ")}` : ""} · your first save is v1`;
};

/**
 * W3-7: the last line of the blank-grid and task-suite doors. The blank
 * grid's line is computed locally (no request), and so is the task suite's on
 * the real backend, whose imports route refuses `source.kind: "blank"` and
 * whose create saves no version either. In the prototype the server previews
 * the task suite's v1 from the spec create-dataset-manually creates with.
 * `spec`: {kind (rows | task_suite), columns?, number_of_columns?,
 * number_of_rows?}; `name`: the dataset name.
 */
const V1PreviewLine = ({
  name,
  spec,
  enabled = true,
  testId = "v1-preview",
}) => {
  const body = {
    op: "preview",
    source: (({ kind, ...rest }) => ({
      ...rest,
      kind: "blank",
      dataset_kind: kind,
    }))(spec ?? {}),
    target: { new: { name: String(name ?? "").trim() } },
  };
  const local = spec?.kind === "rows" || isRealBackend();
  const named = Boolean(String(name ?? "").trim());
  const q = useQuery({
    queryKey: ["create-v1-preview", body],
    queryFn: () =>
      axios.post(IMPORTS_PATH, body).then((r) => r?.data?.result?.v1 ?? null),
    enabled: Boolean(enabled && named && !local),
    staleTime: 30000,
    retry: false,
    // A refused preview is told inline below, never as a toast over the form.
    meta: { errorHandled: true },
  });
  if (local)
    return enabled && named ? (
      <Typography typography="s3" color="text.secondary" data-testid={testId}>
        {blankGridLine(name, spec)}
      </Typography>
    ) : null;
  if (enabled && q.isError)
    return (
      <Typography
        typography="s3"
        color="text.secondary"
        data-testid={`${testId}-error`}
      >
        Preview unavailable. You can still create the dataset.
      </Typography>
    );
  if (!enabled || !q.data) return null;
  return (
    <Typography typography="s3" color="text.secondary" data-testid={testId}>
      {v1LineText(q.data)}
    </Typography>
  );
};

V1PreviewLine.propTypes = {
  name: PropTypes.string,
  spec: PropTypes.object,
  enabled: PropTypes.bool,
  testId: PropTypes.string,
};

export default V1PreviewLine;
