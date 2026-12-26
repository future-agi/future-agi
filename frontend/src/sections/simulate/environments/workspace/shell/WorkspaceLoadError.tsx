import { useNavigate } from "react-router-dom";
import { Box, Button, Stack } from "@mui/material";

import { paths } from "src/routes/paths";
import EmptyState from "../../components/EmptyState";
import { WORKSPACE_COPY } from "../workspace.constants";

// Resolve failed for a reason other than a clean 404 (server/network error):
// a recoverable error state with a retry, never a silent blank.
export default function WorkspaceLoadError({
  onRetry,
}: {
  onRetry?: () => void;
}) {
  const navigate = useNavigate();
  return (
    <Box sx={{ p: 2 }}>
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={WORKSPACE_COPY.loadError.title}
        body={WORKSPACE_COPY.loadError.body}
        action={
          <Stack direction="row" spacing={1}>
            <Button variant="outlined" size="small" onClick={() => onRetry?.()}>
              {WORKSPACE_COPY.loadError.retry}
            </Button>
            <Button
              variant="contained"
              color="primary"
              size="small"
              onClick={() =>
                navigate(paths.dashboard.simulate.environments.root)
              }
            >
              {WORKSPACE_COPY.notFound.action}
            </Button>
          </Stack>
        }
      />
    </Box>
  );
}
