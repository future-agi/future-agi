import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { useEnvState } from "../../store";
import { useRoleGates } from "../../_mock/previewRole";
import { approveProposalsPatch } from "../../_mock/approveProposals";
import { currentUser } from "../../_mock/scenarioProvenance";

/*
  The builder chat's own Add for the scenarios it just wrote — the same add as
  the batch's "Add N to scenarios" on the Scenarios tab, where you asked.
  Reads live state, so adding (or removing) them there is reflected here.
*/
export default function ChatAddProposals({ envId, ids }) {
  const { envState, patch } = useEnvState(envId);
  const gates = useRoleGates();
  const byId = new Map((envState?.scenarios || []).map((r) => [r.id, r]));
  const rows = ids.map((id) => byId.get(id)).filter(Boolean);
  const waiting = rows.filter((r) => r.proposed && !r.blocked);
  const blocked = rows.filter((r) => r.proposed && r.blocked).length;
  const added = rows.filter((r) => !r.proposed).length;

  const add = () => {
    const { rows: done, patch: p } = approveProposalsPatch(
      envState,
      waiting.map((r) => r.id),
      currentUser().name,
    );
    if (!p) return;
    patch(p);
    enqueueSnackbar(
      done.length === 1
        ? "Added — it joins the environment and runs from now on"
        : `Added ${done.length} — they join the environment and run from now on`,
      { variant: "success" },
    );
  };

  if (!waiting.length)
    return (
      <Stack direction="row" spacing={0.75} alignItems="center">
        <Iconify
          icon="solar:check-circle-linear"
          width={16}
          sx={{ color: added ? "status.success.fg" : "text.disabled" }}
        />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {added
            ? `${added} added to scenarios`
            : "No longer waiting — removed from the Scenarios tab"}
          {blocked ? ` · ${blocked} blocked` : ""}
        </Typography>
      </Stack>
    );

  return (
    <Stack direction="row" spacing={1} alignItems="center">
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled={!gates.canEdit}
        onClick={add}
        startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
      >
        {`Add ${waiting.length} to scenarios`}
      </Button>
      {blocked > 0 && (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {`${blocked} blocked — fix ${blocked === 1 ? "it" : "them"} on the Scenarios tab`}
        </Typography>
      )}
    </Stack>
  );
}
ChatAddProposals.propTypes = {
  envId: PropTypes.string.isRequired,
  ids: PropTypes.arrayOf(PropTypes.string).isRequired,
};
