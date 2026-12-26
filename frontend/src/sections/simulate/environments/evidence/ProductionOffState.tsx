import { Box, Button, Link, Stack } from "@mui/material";
import { useNavigate } from "react-router-dom";
import EmptyState from "src/components/empty-state";
import { paths } from "src/routes/paths";
import useSimulationAccess from "../hooks/useSimulationAccess";
import type { SourceId } from "./sourcePanel";

interface ProductionOffStateProps {
  envId: string;
  onSelectSource: (id: SourceId) => void;
  onClose: () => void;
}

// E10/E11: Shown inside "From production" and "From an Error Feed issue" when a
// workspace admin has turned off "Scenarios from production". Non-production
// sources remain one click away.
export default function ProductionOffState({
  envId,
  onSelectSource,
  onClose,
}: ProductionOffStateProps) {
  const navigate = useNavigate();
  const { canUnlockVersion: isAdmin } = useSimulationAccess();

  return (
    <Box sx={{ p: 2.5 }} data-testid="production-scenarios-off">
      <EmptyState
        variant="no-results"
        icon="solar:shield-warning-linear"
        title="Scenarios from production are turned off"
        description={
          isAdmin
            ? "This workspace does not allow turning production traffic or Error Feed issues into scenarios. Re-enable it in Environment settings, or add scenarios from failing cases, a dataset, or a synthetic transcript."
            : "Your workspace admin turned off scenarios from production. Ask an admin to re-enable it in Environment settings, or add scenarios from failing cases, a dataset, or a synthetic transcript."
        }
        action={
          <Stack
            direction="row"
            spacing={1}
            flexWrap="wrap"
            alignItems="center"
            justifyContent="center"
            useFlexGap
          >
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => onSelectSource("failing")}
            >
              From failing cases
            </Button>
            <Button
              size="small"
              variant="outlined"
              onClick={() => onSelectSource("dataset")}
            >
              From a dataset
            </Button>
            {isAdmin ? (
              <Link
                component="button"
                type="button"
                underline="always"
                typography="s2"
                onClick={() => {
                  onClose();
                  navigate(
                    paths.dashboard.simulate.environments.workspaceTab(
                      envId,
                      "settings",
                    ),
                  );
                }}
              >
                Environment settings
              </Link>
            ) : null}
          </Stack>
        }
      />
    </Box>
  );
}
