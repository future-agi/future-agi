import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  CircularProgress,
  MenuItem,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useCreateTrainerKey } from "src/api/rl-training/trainerKey";
import { RHFSelect } from "src/components/hook-form";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { RL_COPY } from "./rl.constants";
import RlKeyDialog from "./RlKeyDialog";

const COPY = RL_COPY.key;
const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};
const BAR = { bgcolor: "divider", flexShrink: 0 };
// The select's width, shared with its loading bar.
const SCOPE_FLEX = "0 1 300px";

// A scope label with its full text on hover, as a long environment name gets cut.
const scopeLabel = (text) => (
  <Tooltip arrow placement="top" title={text}>
    <span>{text}</span>
  </Tooltip>
);

/*
  Step 2's controls: which environments the key works on (D4), the key there is (masked)
  and New key / Create key. Each create adds a key; older ones keep working. The key there
  is comes with rl-access, so the guide's own loading and error cover it.
*/
export default function RlKeyStep({
  envId,
  envName,
  locked,
  canEdit,
  scope,
  loading,
  trainerKey = null,
  onCreated = null,
  workspaceOnly = false,
}) {
  const create = useCreateTrainerKey(envId);
  const [result, setResult] = useState(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const busy = create.isPending;

  const onCreate = async () => {
    let made;
    try {
      made = { key: await create.mutateAsync({ scope }) };
    } catch (error) {
      // A 400 sends the backend's message in `result`.
      made = {
        error: errorMessage(
          error,
          typeof error?.result === "string" ? error.result : undefined,
        ),
      };
    }
    setResult({ ...made, scope });
    setDialogOpen(true);
    if (made.key) onCreated?.(made.key);
  };

  const keyRead = loading;
  const canCreate = canEdit && !keyRead;
  const hasKey = Boolean(trainerKey);
  const needsLock = !locked && scope === "environment";

  return (
    <Box sx={{ mb: 1 }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minHeight: 30 }}
      >
        {keyRead ? (
          <>
            <Skeleton variant="rounded" width={118} height={16} sx={BAR} />
            {canEdit && (
              <Skeleton
                variant="rounded"
                height={26}
                sx={{ ...BAR, flex: SCOPE_FLEX }}
              />
            )}
            {canEdit && (
              <Skeleton variant="rounded" width={66} height={28} sx={BAR} />
            )}
          </>
        ) : (
          <Typography
            sx={{
              typography: "s3",
              ...(hasKey && { fontFamily: MONO }),
              color: "text.secondary",
              flexShrink: 0,
            }}
          >
            {hasKey
              ? trainerKey.maskedApiKey
              : workspaceOnly
                ? COPY.scopeWorkspace
                : COPY.none}
          </Typography>
        )}
        {canCreate && !workspaceOnly && (
          <RHFSelect
            name="scope"
            size="small"
            disabled={busy}
            inputProps={{ "aria-label": COPY.scopeLabel }}
            sx={{
              width: "auto",
              flex: SCOPE_FLEX,
              minWidth: 0,
              "& .MuiSelect-select": {
                textTransform: "none",
                typography: "s2",
                py: 0.5,
              },
            }}
          >
            <MenuItem value="workspace" sx={{ typography: "s2" }}>
              {scopeLabel(COPY.scopeWorkspace)}
            </MenuItem>
            <MenuItem value="environment" sx={{ typography: "s2" }}>
              {scopeLabel(COPY.scopeEnvironment(envName))}
            </MenuItem>
          </RHFSelect>
        )}
        {canCreate && (
          <Tooltip arrow title={needsLock ? COPY.lockFirst : ""}>
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled={needsLock || busy}
                onClick={onCreate}
                startIcon={
                  busy ? <CircularProgress size={12} color="inherit" /> : null
                }
                sx={OUTLINE}
              >
                {hasKey ? COPY.renew : COPY.create}
              </Button>
            </span>
          </Tooltip>
        )}
      </Stack>
      {canCreate && hasKey && (
        <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}>
          {COPY.earlier}
        </Typography>
      )}
      {keyRead && canEdit && (
        <Skeleton
          variant="text"
          width={300}
          sx={{ typography: "s3", bgcolor: "divider", mt: 0.5 }}
        />
      )}
      <RlKeyDialog
        open={dialogOpen}
        result={result}
        envName={envName}
        onClose={() => setDialogOpen(false)}
      />
    </Box>
  );
}
RlKeyStep.propTypes = {
  envId: PropTypes.string.isRequired,
  envName: PropTypes.string,
  locked: PropTypes.bool,
  canEdit: PropTypes.bool,
  scope: PropTypes.oneOf(["workspace", "environment"]).isRequired,
  // The guide is still loading: show the key's bar.
  loading: PropTypes.bool,
  // rl-access's trainer_key, masked, or null when there is none.
  trainerKey: PropTypes.shape({ maskedApiKey: PropTypes.string }),
  // The new key's api and secret key, for the guide's commands.
  onCreated: PropTypes.func,
  // Ready environments only allow workspace-wide keys, so hide the scope selector.
  workspaceOnly: PropTypes.bool,
};
