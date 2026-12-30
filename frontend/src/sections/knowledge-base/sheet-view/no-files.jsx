import React from "react";
import PropTypes from "prop-types";
import { Link, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { useDatasetSource } from "../datasetSource";

// What the knowledge base's own status says about rows indexed from a dataset.
const ROWS_STATUS = {
  Completed: {
    role: "success",
    label: "Indexed",
    text: "Its rows are indexed and ready to search.",
  },
  Processing: {
    role: "info",
    label: "Indexing",
    text: "Its rows are being indexed.",
  },
  Failed: {
    role: "danger",
    label: "Indexing failed",
    text: "Its rows could not be indexed. Create the knowledge base again to retry.",
  },
};

/**
 * A knowledge base with no files. One built from a dataset never has any: its
 * content is the dataset's rows, so the page names the dataset and says
 * whether they are indexed instead of showing an empty table.
 */
export default function NoFiles({ knowledgeId, status }) {
  const dataset = useDatasetSource(knowledgeId);
  const rows = ROWS_STATUS[status];
  return (
    <Stack
      role="status"
      data-testid="kb-no-files"
      alignItems="center"
      justifyContent="center"
      spacing={1}
      sx={{ height: 1, px: 2, textAlign: "center" }}
    >
      {rows ? <StatusBadge role={rows.role} label={rows.label} /> : null}
      <Typography variant="m3" fontWeight="fontWeightMedium">
        {dataset ? (
          <>
            {"Built from the dataset "}
            <Link
              component={RouterLink}
              to={`/dashboard/develop/${dataset.id}`}
            >
              {dataset.name}
            </Link>
          </>
        ) : (
          "No files in this knowledge base"
        )}
      </Typography>
      <Typography variant="s1" color="text.secondary">
        {dataset
          ? rows?.text ?? "Its rows are waiting to be indexed."
          : "A knowledge base built from a dataset holds its rows, which are not listed as files. Use Add docs to add files."}
      </Typography>
    </Stack>
  );
}

NoFiles.propTypes = {
  knowledgeId: PropTypes.string,
  status: PropTypes.string,
};
