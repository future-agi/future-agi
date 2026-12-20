import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  FormLabel,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";

import { ClosableDialog } from "src/components/custom-dialog";

import AttachErrorAlert from "./AttachErrorAlert";
import { attachErrorCopy } from "./attachErrors";
import {
  AGENT_TYPES,
  DEFAULT_ENVIRONMENT,
  ENVIRONMENTS,
  NAME_MAX,
  environmentOf,
  occupantOf,
  occupantSentence,
} from "./attachModel";
import { useAgentsAttachWrites, useAttachAgents } from "./useAgentAttach";

/**
 * Add an Observe project to a hosted agent: choose an agent (or create one),
 * then an environment, then Save. An environment that already holds
 * something says what, and Save asks before replacing it. Refusals show the
 * envelope's cause and next; environment_taken links the agent that holds
 * the project; environment_derived links the deployment that owns the
 * environment; name_taken stays on the name field.
 */
export default function AttachAgentDialog({
  open,
  mode = "add",
  projectId,
  current = null,
  onClose,
}) {
  const theme = useTheme();
  const fullScreen = useMediaQuery(theme.breakpoints.down("sm"), {
    noSsr: true,
  });
  const titleId = "agents-attach-dialog-title";
  const agentsQuery = useAttachAgents();
  const { create, save } = useAgentsAttachWrites();

  const [search, setSearch] = useState("");
  const [agentId, setAgentId] = useState(current?.agentId || "");
  const [env, setEnv] = useState(current?.env || DEFAULT_ENVIRONMENT);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");
  const [newType, setNewType] = useState("workflow");
  const [confirmReplace, setConfirmReplace] = useState(false);

  const agents = useMemo(() => agentsQuery.data || [], [agentsQuery.data]);
  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const rows = needle
      ? agents.filter((agent) => agent.name.toLowerCase().includes(needle))
      : agents;
    // The chosen agent stays in view while the search narrows the rest.
    const chosen = agents.find((agent) => agent.id === agentId);
    return chosen && !rows.includes(chosen) ? [chosen, ...rows] : rows;
  }, [agents, search, agentId]);

  const chosen = agents.find((agent) => agent.id === agentId) || null;
  const environment = environmentOf(chosen, env);
  const occupant = occupantOf(environment);
  const holdsThisProject =
    occupant?.kind === "observe" && occupant.value === String(projectId);
  const needsReplace = Boolean(occupant) && !holdsThisProject;
  // Nothing to send only while the live list still holds the project there
  // (after a Change whose removal went through but whose add was refused,
  // Save must add it again).
  const unchanged =
    Boolean(current) &&
    current.agentId === agentId &&
    current.env === env &&
    holdsThisProject;

  const createError = attachErrorCopy(create.error, {
    fallbackCause: "Not created",
  });
  const nameTaken = createError?.code === "name_taken";

  const busy = save.isPending || create.isPending;
  const trimmed = newName.trim();

  const close = () => {
    if (busy) return;
    onClose?.();
  };

  const runSave = () => {
    if (!chosen) return;
    setConfirmReplace(false);
    if (create.error) create.reset();
    save.start(
      {
        projectId: String(projectId),
        agentId: chosen.id,
        env,
        from: current,
      },
      { onSuccess: () => onClose?.() },
    );
  };

  const submit = () => {
    if (!chosen) return;
    if (unchanged) {
      onClose?.();
      return;
    }
    if (needsReplace && !confirmReplace) {
      setConfirmReplace(true);
      return;
    }
    runSave();
  };

  const onCreate = () => {
    if (!trimmed || trimmed.length > NAME_MAX) return;
    if (save.error) save.reset();
    create.start(
      { name: trimmed, type: newType },
      {
        onSuccess: (agent) => {
          setAgentId(agent.id);
          setCreating(false);
          setNewName("");
          setSearch("");
          setConfirmReplace(false);
        },
      },
    );
  };

  const choose = (id) => {
    setAgentId(id);
    setConfirmReplace(false);
    save.reset();
  };

  return (
    <ClosableDialog
      open={open}
      onClose={close}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="sm"
      fullScreen={fullScreen}
    >
      <DialogTitle id={titleId} sx={{ typography: "m1", fontWeight: 600 }}>
        {mode === "change" ? "Change agent" : "Add to agent"}
      </DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2.5}>
          <Typography variant="body2" color="text.secondary">
            The agent&apos;s record shows this project&apos;s traces under the
            environment you choose, next to its deployments.
            {current && " Saving moves it out of the agent that holds it now."}
          </Typography>

          <FormControl component="fieldset">
            <FormLabel component="legend" id="agents-attach-agent-label">
              Agent
            </FormLabel>
            <TextField
              size="small"
              label="Search agents"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              sx={{ mt: 1, mb: 1 }}
              fullWidth
            />
            {agentsQuery.isLoading ? (
              <Box
                sx={{ display: "flex", gap: 1, alignItems: "center", py: 1 }}
              >
                <CircularProgress size={16} />
                <Typography variant="body2">Loading agents…</Typography>
              </Box>
            ) : agentsQuery.isError ? (
              <Alert
                severity="error"
                variant="outlined"
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={() => agentsQuery.refetch()}
                  >
                    Try again
                  </Button>
                }
              >
                {agentsQuery.error?.title || "Agents didn't load"}{" "}
                {agentsQuery.error?.message}
              </Alert>
            ) : (
              <RadioGroup
                aria-labelledby="agents-attach-agent-label"
                value={agentId}
                onChange={(event) => choose(event.target.value)}
                sx={{
                  maxHeight: 220,
                  overflowY: "auto",
                  flexWrap: "nowrap",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  px: 1.5,
                  py: 0.5,
                }}
              >
                {visible.length === 0 && (
                  <Typography variant="body2" color="text.secondary" py={1}>
                    {search.trim()
                      ? "No agent matches that search."
                      : "No agents yet. Create one below."}
                  </Typography>
                )}
                {visible.map((agent) => (
                  <FormControlLabel
                    key={agent.id}
                    value={agent.id}
                    control={<Radio size="small" />}
                    label={agent.name}
                    sx={{ "& .MuiFormControlLabel-label": { fontSize: 14 } }}
                  />
                ))}
              </RadioGroup>
            )}

            {creating ? (
              <Stack
                direction={{ xs: "column", sm: "row" }}
                spacing={1}
                sx={{ mt: 1.5 }}
                alignItems={{ sm: "flex-start" }}
              >
                <TextField
                  size="small"
                  label="Agent name"
                  value={newName}
                  onChange={(event) => {
                    setNewName(event.target.value);
                    if (create.error) create.reset();
                  }}
                  inputProps={{ maxLength: NAME_MAX }}
                  error={nameTaken}
                  helperText={nameTaken ? createError.cause : undefined}
                  sx={{ flex: 1 }}
                  autoFocus
                />
                <TextField
                  select
                  size="small"
                  label="Agent type"
                  value={newType}
                  onChange={(event) => {
                    setNewType(event.target.value);
                    if (create.error) create.reset();
                  }}
                  SelectProps={{ native: true }}
                  sx={{ minWidth: 140 }}
                >
                  {AGENT_TYPES.map((type) => (
                    <option key={type.value} value={type.value}>
                      {type.label}
                    </option>
                  ))}
                </TextField>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={onCreate}
                  disabled={!trimmed || create.isPending}
                  sx={{ whiteSpace: "nowrap" }}
                >
                  Create agent
                </Button>
              </Stack>
            ) : (
              <Box sx={{ mt: 1 }}>
                <Button
                  size="small"
                  onClick={() => {
                    create.reset();
                    setCreating(true);
                  }}
                >
                  New agent
                </Button>
              </Box>
            )}
            {create.error && !nameTaken && (
              <AttachErrorAlert
                error={create.error}
                fallbackCause="Not created"
                onRetry={create.retry}
                onFreshRetry={onCreate}
                pending={create.isPending}
                sx={{ mt: 1 }}
              />
            )}
          </FormControl>

          {chosen && (
            <FormControl component="fieldset">
              <FormLabel component="legend" id="agents-attach-env-label">
                Environment
              </FormLabel>
              <RadioGroup
                row
                aria-labelledby="agents-attach-env-label"
                value={env}
                onChange={(event) => {
                  setEnv(event.target.value);
                  setConfirmReplace(false);
                  save.reset();
                }}
              >
                {ENVIRONMENTS.map((option) => (
                  <FormControlLabel
                    key={option.name}
                    value={option.name}
                    control={<Radio size="small" />}
                    label={option.label}
                  />
                ))}
              </RadioGroup>
              {holdsThisProject ? (
                <Typography variant="body2" color="text.secondary">
                  {env} already holds this project.
                </Typography>
              ) : (
                occupant && (
                  <Typography variant="body2" color="warning.main">
                    {occupantSentence(env, occupant)}
                  </Typography>
                )
              )}
            </FormControl>
          )}

          {confirmReplace && needsReplace && (
            <Alert
              severity="warning"
              variant="outlined"
              action={
                <Stack direction="row" spacing={1}>
                  <Button
                    color="inherit"
                    size="small"
                    onClick={() => setConfirmReplace(false)}
                    disabled={save.isPending}
                  >
                    Don&apos;t replace
                  </Button>
                  <Button
                    color="warning"
                    size="small"
                    variant="contained"
                    onClick={submit}
                    disabled={save.isPending}
                  >
                    Replace
                  </Button>
                </Stack>
              }
            >
              <strong>Replace what {env} holds?</strong>
            </Alert>
          )}

          {save.error && (
            <AttachErrorAlert
              error={save.error}
              fallbackCause="Not saved"
              agents={agents}
              projectId={String(projectId)}
              targetAgentId={agentId}
              deploymentId={
                save.error?.attachStep === "clear"
                  ? null
                  : environment?.deployment || null
              }
              onRetry={save.retry}
              onFreshRetry={runSave}
              pending={save.isPending}
            />
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={close}
          disabled={busy}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={submit}
          disabled={!chosen || busy || (confirmReplace && needsReplace)}
          startIcon={save.isPending ? <CircularProgress size={14} /> : null}
        >
          Save
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

AttachAgentDialog.propTypes = {
  open: PropTypes.bool,
  mode: PropTypes.oneOf(["add", "change"]),
  projectId: PropTypes.string.isRequired,
  current: PropTypes.shape({
    agentId: PropTypes.string,
    env: PropTypes.string,
  }),
  onClose: PropTypes.func,
};
