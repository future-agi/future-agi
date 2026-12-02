import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { ClosableDialog } from "src/components/custom-dialog";
import { useConnectedAgents, useSimStore } from "../store";
import { fitsEnvChannel } from "../_mock/agentSwitch";
import { agentRecordOf } from "../_mock/envCopy";
import {
  TEMPLATE_TYPE_LABEL,
  environmentFromTemplate,
} from "../_mock/envTemplates";
import { buildableAgentsOf } from "./worldSource";

const label = { typography: "s3", fontWeight: 600, mb: 0.5 };

/**
 * Use a template with one of your agents: pick a compatible agent, name the
 * environment, and it's created from the template's snapshot.
 */
export default function UseTemplateDialog({ template, onClose }) {
  const { agents, state } = useConnectedAgents();
  const { dispatch } = useSimStore();
  const navigate = useNavigate();
  const choices = useMemo(
    () =>
      template
        ? buildableAgentsOf(agents).filter((a) =>
            fitsEnvChannel(a, { surface: template.surface }, state),
          )
        : [],
    [agents, template, state],
  );
  const [agentKey, setAgentKey] = useState("");
  const [name, setName] = useState("");
  const [nameEdited, setNameEdited] = useState(false);
  const agent = choices.find((a) => a.key === agentKey) || null;

  useEffect(() => {
    if (!template) return;
    setAgentKey(choices[0]?.key || "");
    setNameEdited(false);
  }, [template?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!template || nameEdited) return;
    setName(agent ? `${template.name} · ${agent.name}` : template.name);
  }, [template?.id, agent?.key, nameEdited]); // eslint-disable-line react-hooks/exhaustive-deps

  const create = () => {
    if (!agent) return;
    const now = new Date().toISOString();
    const envId = `env-tpl-${Math.random().toString(36).slice(2, 8)}`;
    const { env, patch } = environmentFromTemplate({
      template,
      envId,
      name: name.trim() || template.name,
      now,
    });
    dispatch({ type: "adoptEnvironment", env, now });
    dispatch({ type: "patchEnvState", envId, patch });
    dispatch({
      type: "changeEnvAgent",
      envId,
      agent: agentRecordOf(agent),
      versions: agent.versions,
      activeLabel: agent.production || agent.latest,
    });
    onClose();
    navigate(paths.dashboard.simulate.environmentDetail(envId));
  };

  return (
    <ClosableDialog open={!!template} onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>
        <Typography sx={{ typography: "m2", fontWeight: 600 }}>
          Use with your agent
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.subtitle", mt: 0.25 }}>
          {template
            ? `${template.name} v${template.version} · ${TEMPLATE_TYPE_LABEL[template.type] || "Chat"}`
            : ""}
        </Typography>
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.75} sx={{ pt: 0.5 }}>
          {choices.length ? (
            <>
              <Box>
                <Typography sx={label}>Agent</Typography>
                <Select
                  size="small"
                  fullWidth
                  value={agentKey}
                  onChange={(e) => setAgentKey(e.target.value)}
                  inputProps={{ "aria-label": "Agent" }}
                  sx={{ typography: "s2" }}
                >
                  {choices.map((a) => (
                    <MenuItem
                      key={a.key}
                      value={a.key}
                      sx={{ typography: "s2" }}
                    >
                      {a.name}
                    </MenuItem>
                  ))}
                </Select>
              </Box>
              <Box>
                <Typography sx={label}>Environment name</Typography>
                <TextField
                  size="small"
                  fullWidth
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value);
                    setNameEdited(true);
                  }}
                  inputProps={{ "aria-label": "Environment name" }}
                />
              </Box>
            </>
          ) : (
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {`No connected ${(TEMPLATE_TYPE_LABEL[template?.type] || "chat").toLowerCase()} agent fits this template.`}
            </Typography>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {choices.length ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!agent || !name.trim()}
            onClick={create}
          >
            Create environment
          </Button>
        ) : (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => {
              onClose();
              navigate(`${paths.dashboard.agents}/connect`);
            }}
          >
            Connect an agent
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}
UseTemplateDialog.propTypes = {
  template: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
