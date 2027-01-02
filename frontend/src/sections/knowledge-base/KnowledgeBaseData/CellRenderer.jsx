import React from "react";
import { Box, IconButton } from "@mui/material";
import PropTypes from "prop-types";
import { format } from "date-fns";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import StatusBadge from "src/components/status-badge/StatusBadge";

// Design system: a file's processing state renders through the shared
// StatusBadge. "Completed" here means the files are processed and ready to
// use, so it takes the success role (green) — unlike a run's "Completed",
// which means finished with mixed results and stays neutral.
const STATUS_KEY = {
  Processing: "running",
  Failed: "failed",
  Completed: "completed",
};
const STATUS_ROLE = { Completed: "success" };

export const kbStatusLabel = (value) =>
  value === "PartialCompleted" ? "Some files failed" : value;

export const ProcessingStatusCell = ({
  value,
  data,
  onRetry,
  retrying = false,
}) => {
  const status = value === "PartialCompleted" ? "Failed" : value;
  // A knowledge base made from a dataset has rows and no files (only the
  // list sends the count). Retry reads failed files only: none to offer.
  const noFiles = data?.files_uploaded === 0;
  let label = kbStatusLabel(value);
  if (noFiles && value === "PartialCompleted") label = "Some rows failed";
  // Created without files (the SDK can), which are added later.
  if (noFiles && value === "NotStarted") label = "No files yet";
  // A finished file can say why it should be read again, for example because its
  // text was stored without signs such as < and >.
  const failed = status === "Failed";
  const note = failed
    ? data?.error
    : status === "Completed" && data?.read_again;
  const noteLabel = failed ? "Indexing error" : "Read again";
  const restartLabel = failed ? "Retry indexing" : "Read again";

  return (
    <Box
      sx={{
        height: "100%",
        width: "fit-content",
        display: "flex",
        justifyContent: "flex-start",
        alignItems: "center",
        gap: 0.5,
      }}
    >
      <StatusBadge
        status={STATUS_KEY[status] || "queued"}
        role={STATUS_ROLE[status]}
        label={label}
      />
      {note && (
        <CustomTooltip show={true} title={note} arrow>
          <IconButton
            size="small"
            aria-label={`${noteLabel}: ${note}`}
            onClick={(event) => event.stopPropagation()}
            sx={{ p: 0.25, color: "text.secondary" }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              color="text.secondary"
              width={13}
              height={13}
            />
          </IconButton>
        </CustomTooltip>
      )}
      {(failed || note) && !noFiles && typeof onRetry === "function" && (
        <CustomTooltip show={true} title={restartLabel} arrow>
          <IconButton
            size="small"
            aria-label={restartLabel}
            data-testid="kb-retry-button"
            disabled={retrying}
            onClick={(event) => {
              event.stopPropagation();
              onRetry(data);
            }}
            sx={{ p: 0.25, color: "text.secondary" }}
          >
            <Iconify
              icon="solar:restart-linear"
              color="text.secondary"
              width={13}
              height={13}
            />
          </IconButton>
        </CustomTooltip>
      )}
    </Box>
  );
};

ProcessingStatusCell.propTypes = {
  value: PropTypes.string,
  data: PropTypes.object,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
};

export const DateFormat = ({ value }) => {
  const newData = value
    ? format(new Date(value), "dd/MM/yyyy, HH:mm aaa")
    : value;
  return (
    <Box
      sx={{
        height: "100%",
        width: "100%",
        display: "flex",
        justifyContent: "flex-start",
        alignItems: "center",
      }}
    >
      {newData}
    </Box>
  );
};

DateFormat.propTypes = {
  value: PropTypes.string,
};
