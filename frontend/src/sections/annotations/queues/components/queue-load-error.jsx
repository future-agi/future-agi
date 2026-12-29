import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { paths } from "src/routes/paths";
import EmptyState from "src/sections/common/ux/EmptyState";

// The server answers 404 for a deleted queue and for one of a workspace the
// person cannot open, so both read the same.
// eslint-disable-next-line react-refresh/only-export-components
export const isQueueUnavailable = (error) =>
  [403, 404].includes(error?.statusCode ?? error?.response?.status);

/** What a queue's page shows when the queue itself could not be read. */
export default function QueueLoadError({ error, onRetry }) {
  const unavailable = isQueueUnavailable(error);
  const back = {
    label: "Back to queues",
    href: paths.dashboard.annotations.queues,
  };
  return (
    <Box
      role="alert"
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        height: "80vh",
      }}
    >
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={unavailable ? "Queue not found" : "Couldn't load this queue"}
        body={
          unavailable
            ? "It was deleted, or it isn't shared with you in this workspace. Check the link and your workspace, or ask for access."
            : "Try again, or go back to your queues."
        }
        actions={
          unavailable
            ? [back]
            : [{ label: "Try again", onClick: onRetry }, back]
        }
      />
    </Box>
  );
}

QueueLoadError.propTypes = {
  error: PropTypes.object,
  onRetry: PropTypes.func.isRequired,
};
