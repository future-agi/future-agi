import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  List,
  ListItemButton,
  ListItemText,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import { paths } from "src/routes/paths";
import { AGENT_TYPES } from "src/sections/agents/constants";

function channelLabel(simulationType) {
  return simulationType === AGENT_TYPES.VOICE ? "voice" : "chat";
}

// The environments list filters on agent_type voice/chat and status completed
// (a built environment), the same values the Environments list sends.
function environmentAgentType(simulationType) {
  return simulationType === AGENT_TYPES.VOICE ? "voice" : "chat";
}

export default function UsePersonaInEnvironmentDialog({
  open,
  persona,
  onClose,
}) {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const agentType = environmentAgentType(persona?.simulationType);
  const channel = channelLabel(persona?.simulationType);

  const { data, isLoading, isError } = useQuery({
    queryKey: ["use-persona-environments", agentType, search],
    queryFn: () =>
      listHarnessEnvironments({
        agentType,
        status: "completed",
        search: search.trim() || undefined,
        limit: 50,
      }),
    enabled: Boolean(open && persona?.id),
    retry: false,
  });

  const environments = data?.results || [];

  const handleSelect = (env) => {
    const envId = env?.job_id || env?.id;
    if (!envId || !persona?.id) return;
    onClose();
    navigate(
      `${paths.dashboard.simulate.environments.detail(envId)}?run=1&persona=${encodeURIComponent(persona.id)}`,
      { state: { personaName: persona.name } },
    );
  };

  return (
    <ClosableDialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Use {persona?.name || "persona"} in environment</DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2}>
          <Typography variant="body2" color="text.secondary">
            Choose a compatible {channel} environment to open its run plan with
            this persona attached.
          </Typography>
          <TextField
            size="small"
            fullWidth
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={`Search ready ${channel} environments...`}
            inputProps={{ "aria-label": "Search compatible environments" }}
          />
          {isLoading ? (
            <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
              <CircularProgress size={24} />
            </Box>
          ) : isError ? (
            <Typography variant="body2" color="error">
              Could not load compatible environments.
            </Typography>
          ) : environments.length === 0 ? (
            <Stack spacing={1.5} alignItems="flex-start" sx={{ py: 2 }}>
              <Typography variant="body2" color="text.secondary">
                No ready {channel} environments match yet.
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={() => {
                  onClose();
                  navigate(paths.dashboard.simulate.environments.root);
                }}
              >
                Go to Environments
              </Button>
            </Stack>
          ) : (
            <List
              disablePadding
              sx={{
                maxHeight: 320,
                overflowY: "auto",
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              {environments.map((env) => {
                const envId = env.job_id || env.id;
                const title = env.name || env.overview?.name || envId;
                const agentName = env.agent_name || env.agent?.name || "";
                const count = env.scenarios_count ?? env.scenario_count ?? null;
                const secondary = [
                  agentName,
                  count != null
                    ? `${count} ${count === 1 ? "scenario" : "scenarios"}`
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ");
                return (
                  <ListItemButton
                    key={envId}
                    onClick={() => handleSelect(env)}
                    divider
                    data-testid={`use-persona-env-${envId}`}
                  >
                    <ListItemText
                      primary={title}
                      secondary={secondary || undefined}
                    />
                    <Iconify
                      icon="solar:play-linear"
                      width={14}
                      sx={{ color: "text.secondary", ml: 1 }}
                    />
                  </ListItemButton>
                );
              })}
            </List>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} color="inherit">
          Cancel
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

UsePersonaInEnvironmentDialog.propTypes = {
  open: PropTypes.bool,
  persona: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
