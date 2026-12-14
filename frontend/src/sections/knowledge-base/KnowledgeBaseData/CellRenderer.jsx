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

// v2.1 g8 (kb:page): a knowledge base with a file that failed is not
// processing; it says that some files failed (the files list names them).
export const kbStatusLabel = (value) =>
  value === "PartialCompleted" ? "Some files failed" : value;

export const ProcessingStatusCell = ({
  value,
  data,
  onRetry,
  retrying = false,
}) => {
  const status = value === "PartialCompleted" ? "Failed" : value;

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
        label={kbStatusLabel(value)}
      />
      {status === "Failed" && data?.error && (
        <CustomTooltip show={true} title={data.error} arrow>
          <IconButton
            size="small"
            aria-label={`Indexing error: ${data.error}`}
            onClick={(event) => event.stopPropagation()}
            sx={{ p: 0.25, color: "text.secondary" }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              color="text.secondary"
              width={14}
              height={14}
            />
          </IconButton>
        </CustomTooltip>
      )}
      {status === "Failed" && typeof onRetry === "function" && (
        <CustomTooltip show={true} title="Retry indexing" arrow>
          <IconButton
            size="small"
            aria-label="Retry indexing"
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
              width={14}
              height={14}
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
