import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar, closeSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { ClosableDialog } from "src/components/custom-dialog";
import { useSimStore } from "../store";
import {
  TEMPLATE_WORKSPACE,
  buildTemplate,
  shortDate,
  templateCountsOf,
  templateOfEnv,
} from "../_mock/envTemplates";

const label = { typography: "s3", fontWeight: 600, mb: 0.5 };

/* One row of the key-value table: what, and how much. */
function Row({ k, children }) {
  return (
    <Stack
      direction="row"
      spacing={1.5}
      sx={{
        py: 0.75,
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: 110,
          flexShrink: 0,
        }}
      >
        {k}
      </Typography>
      <Typography
        sx={{
          typography: "s2",
          color: "text.secondary",
          flex: 1,
          minWidth: 0,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {children}
      </Typography>
    </Stack>
  );
}
Row.propTypes = { k: PropTypes.string, children: PropTypes.node };

/**
 * Save an environment as a template: a snapshot of its world, tools, rules,
 * scenarios and evaluations to start new environments from. An environment
 * that already has a template saves a new version of it.
 */
export default function SaveTemplateDialog({ open, env, envState, onClose }) {
  const { state, dispatch } = useSimStore();
  const navigate = useNavigate();
  const previous = useMemo(
    () => templateOfEnv(state.envTemplates, env.id),
    [state.envTemplates, env.id],
  );
  const counts = useMemo(
    () => templateCountsOf(env, envState),
    [env, envState],
  );
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  useEffect(() => {
    if (!open) return;
    setName(previous?.name || env.name);
    setDescription(previous?.description || "");
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = () => {
    const template = buildTemplate({
      env,
      envState,
      name,
      description,
      previous,
    });
    dispatch({ type: "saveEnvTemplate", template });
    onClose();
    enqueueSnackbar(
      previous
        ? `Template updated to v${template.version} · it's in Your templates`
        : "Saved as a template · it's in Your templates",
      {
        variant: "success",
        action: (key) => (
          <Button
            size="small"
            color="inherit"
            onClick={() => {
              closeSnackbar(key);
              navigate(
                `${paths.dashboard.simulate.environments}?view=worlds&group=team`,
              );
            }}
          >
            View
          </Button>
        ),
      },
    );
  };

  return (
    <ClosableDialog open={open} onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>
        <Typography sx={{ typography: "m2", fontWeight: 600 }}>
          {previous ? "Update template" : "Save as a template"}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.subtitle", mt: 0.25 }}>
          {previous
            ? `Template v${previous.version} saved ${shortDate(previous.savedAt)}. Saving makes v${previous.version + 1}.`
            : "Start new environments from this one."}
        </Typography>
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.75} sx={{ pt: 0.5 }}>
          <Box>
            <Typography sx={label}>Name</Typography>
            <TextField
              size="small"
              fullWidth
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ "aria-label": "Template name" }}
            />
          </Box>
          <Box>
            <Typography sx={label}>Description (optional)</Typography>
            <TextField
              size="small"
              fullWidth
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="One line on what it's for"
              inputProps={{ "aria-label": "Template description" }}
            />
          </Box>
          <Box>
            <Typography sx={label}>What it copies</Typography>
            <Box
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                px: 1.5,
              }}
            >
              <Row k="World and tools">
                {env.name} · {counts.tools} tool{counts.tools === 1 ? "" : "s"}
              </Row>
              <Row k="Rules">
                {counts.rules} rule{counts.rules === 1 ? "" : "s"}
              </Row>
              <Row k="Scenarios">{counts.scenarios}</Row>
              <Row k="Evaluations">{counts.evals}</Row>
            </Box>
            <Typography
              sx={{ typography: "s2", color: "text.tertiary", mt: 0.75 }}
            >
              Not copied: the agent, runs, Epochs and history.
            </Typography>
          </Box>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Who sees it: everyone in {TEMPLATE_WORKSPACE}
          </Typography>
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!name.trim()}
          onClick={save}
        >
          Save template
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
SaveTemplateDialog.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.object.isRequired,
  envState: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
