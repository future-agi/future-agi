import { useNavigate } from "react-router-dom";
import { Box, Button } from "@mui/material";

import { paths } from "src/routes/paths";
import EmptyState from "../../components/EmptyState";
import { WORKSPACE_COPY } from "../workspace.constants";

export default function WorkspaceNotFound() {
  const navigate = useNavigate();
  return (
    <Box sx={{ p: 2 }}>
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={WORKSPACE_COPY.notFound.title}
        body={WORKSPACE_COPY.notFound.body}
        action={
          <Button
            variant="contained"
            color="primary"
            size="small"
            onClick={() => navigate(paths.dashboard.simulate.environments.root)}
          >
            {WORKSPACE_COPY.notFound.action}
          </Button>
        }
      />
    </Box>
  );
}
