// HO D9 · `Add a group` on the Data tab's and the experiment page's
// evaluation list: pick a group (AddEvalGroupButton's menu), choose its
// members (the ones already added start off), map the keys they read once,
// and Apply through eval-groups/apply-eval-group/ (DATASET or EXPERIMENT).
// On the experiment page the keys that read the run's output are fixed to
// it (Run output): an experiment eval scores its runs' stored outputs.
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Checkbox,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { ClosableDialog } from "src/components/custom-dialog";
import { useMutation, useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { gridColumnsFromConfig } from "src/sections/common/filters/gridDoorModel";
import AddEvalGroupButton from "./AddEvalGroupButton";
import {
  applyBlocked,
  applyBody,
  appliedText,
  autoMapping,
  groupKeys,
  IN_APPLY_DIALOG,
  memberModelLine,
  notifyApplyError,
  notifyRefused,
  RUN_OUTPUT_LABEL,
  runOutputMapping,
} from "./applyGroupModel";

function ApplyBody({
  pick,
  page,
  datasetId,
  experimentId,
  savedEvals,
  onDone,
}) {
  const members = pick.detail?.members ?? [];
  const name = pick.detail?.eval_group?.name ?? pick.group?.name ?? "";
  const already = new Set(pick.skipped.map((s) => s.member.eval_template_id));
  const [deselected, setDeselected] = useState([...already]);
  const { data: table } = useQuery(
    getDatasetQueryOptions(datasetId, 0, [], [], ""),
  );
  const columns = useMemo(
    () => gridColumnsFromConfig(table?.data?.result?.column_config),
    [table],
  );
  const keys = groupKeys(members, deselected);
  const auto = useMemo(
    () =>
      autoMapping([...keys.required, ...keys.optional], columns, savedEvals),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [columns, savedEvals, keys.required.join(), keys.optional.join()],
  );
  const fixed = useMemo(
    () => runOutputMapping([...keys.required, ...keys.optional], page),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [page, keys.required.join(), keys.optional.join()],
  );
  const [picked, setPicked] = useState({});
  const mapping = { ...auto, ...picked, ...fixed };
  const blocked = applyBlocked({ members, deselected, mapping });
  const apply = useMutation({
    mutationFn: () =>
      axios.post(
        endpoints.develop.eval.applyEvalGroup,
        applyBody({
          groupId: pick.group.id,
          page,
          datasetId,
          experimentId,
          mapping,
          deselected,
        }),
      ),
    onSuccess: (res) => {
      const refused = res?.data?.refused ?? [];
      const n = members.length - deselected.length - refused.length;
      const run = res?.data?.result?.run;
      enqueueSnackbar(appliedText(name, n, page, run), { variant: "success" });
      notifyRefused(res, enqueueSnackbar);
      onDone(true);
    },
    // This toast says why, with the dialog's action for a built-in
    // evaluation left out (the dialog stays open); the app's error handler
    // adds none.
    meta: { errorHandled: true },
    onError: (e) => notifyApplyError(e, enqueueSnackbar, IN_APPLY_DIALOG),
  });
  const toggle = (id) =>
    setDeselected((d) =>
      d.includes(id) ? d.filter((x) => x !== id) : [...d, id],
    );
  const keyField = (k, required) =>
    fixed[k] ? (
      <TextField
        key={k}
        size="small"
        label={required ? k : `${k} (optional)`}
        value={RUN_OUTPUT_LABEL}
        InputProps={{ readOnly: true }}
        sx={{ minWidth: 220, flex: 1 }}
        inputProps={{
          "data-testid": `apply-group-key-${k}`,
          "data-fixed": fixed[k],
        }}
      />
    ) : (
      <TextField
        key={k}
        select
        size="small"
        label={required ? k : `${k} (optional)`}
        value={mapping[k] ?? ""}
        onChange={(e) => setPicked((m) => ({ ...m, [k]: e.target.value }))}
        sx={{ minWidth: 220, flex: 1 }}
        inputProps={{ "data-testid": `apply-group-key-${k}` }}
      >
        {!required ? <MenuItem value="">None</MenuItem> : null}
        {columns.map((c) => (
          <MenuItem key={c.id} value={c.id}>
            {c.name}
          </MenuItem>
        ))}
      </TextField>
    );
  return (
    <>
      <DialogContent>
        <Typography typography="s2" color="text.secondary" sx={{ mb: 1 }}>
          {page === "experiment"
            ? "Each evaluation is added to this experiment and scores its runs' stored outputs."
            : "Each evaluation is added to this dataset. Run them from this list to score the rows."}
        </Typography>
        <Stack data-testid="apply-group-members">
          {members.map((m) => (
            <FormControlLabel
              key={m.eval_template_id}
              control={
                <Checkbox
                  size="small"
                  checked={!deselected.includes(m.eval_template_id)}
                  onChange={() => toggle(m.eval_template_id)}
                />
              }
              label={
                <Box>
                  <Typography typography="s2">
                    {m.name}
                    {already.has(m.eval_template_id) ? (
                      <Typography
                        component="span"
                        typography="s3"
                        color="text.secondary"
                      >
                        {" · already added"}
                      </Typography>
                    ) : null}
                  </Typography>
                  {memberModelLine(m) ? (
                    <Typography
                      typography="s3"
                      color={m.apply_refusal ? "error.main" : "text.secondary"}
                      data-testid={`apply-group-member-model-${m.eval_template_id}`}
                    >
                      {memberModelLine(m)}
                    </Typography>
                  ) : null}
                </Box>
              }
            />
          ))}
        </Stack>
        {keys.required.length || keys.optional.length ? (
          <Box sx={{ mt: 1.5 }}>
            <Typography typography="s2" fontWeight="fontWeightMedium">
              Map the keys they read
            </Typography>
            <Stack direction="row" flexWrap="wrap" gap={1.5} sx={{ mt: 1 }}>
              {keys.required.map((k) => keyField(k, true))}
              {keys.optional.map((k) => keyField(k, false))}
            </Stack>
          </Box>
        ) : null}
        {blocked ? (
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ mt: 1.5 }}
            data-testid="apply-group-blocked"
          >
            {blocked}
          </Typography>
        ) : null}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button color="inherit" onClick={() => onDone(false)}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          disabled={Boolean(blocked)}
          loading={apply.isPending}
          onClick={() => apply.mutate()}
          data-testid="apply-group-apply"
        >
          {`Apply ${name}`}
        </LoadingButton>
      </DialogActions>
    </>
  );
}

ApplyBody.propTypes = {
  pick: PropTypes.object.isRequired,
  page: PropTypes.oneOf(["dataset", "experiment"]).isRequired,
  datasetId: PropTypes.string.isRequired,
  experimentId: PropTypes.string,
  savedEvals: PropTypes.array,
  onDone: PropTypes.func.isRequired,
};

/** The button and its dialog; `onApplied()` refreshes the host's list. */
export default function ApplyEvalGroupButton({
  page,
  datasetId,
  experimentId,
  savedEvals = [],
  onApplied,
}) {
  const [pick, setPick] = useState(null);
  const existing = (savedEvals ?? []).map((e) => ({
    templateId: e.template_id ?? e.templateId,
    name: e.name,
  }));
  return (
    <>
      <AddEvalGroupButton existing={existing} onPick={setPick} />
      <ClosableDialog
        open={Boolean(pick)}
        onClose={() => setPick(null)}
        maxWidth={false}
        PaperProps={{ sx: { width: 560 } }}
        data-testid="apply-group-dialog"
      >
        {pick ? (
          <>
            <DialogTitle>
              {`Add ${pick.detail?.eval_group?.name ?? pick.group?.name} to this ${page}`}
            </DialogTitle>
            <ApplyBody
              pick={pick}
              page={page}
              datasetId={datasetId}
              experimentId={experimentId}
              savedEvals={savedEvals}
              onDone={(applied) => {
                setPick(null);
                if (applied) onApplied?.();
              }}
            />
          </>
        ) : null}
      </ClosableDialog>
    </>
  );
}

ApplyEvalGroupButton.propTypes = {
  page: PropTypes.oneOf(["dataset", "experiment"]).isRequired,
  datasetId: PropTypes.string.isRequired,
  experimentId: PropTypes.string,
  savedEvals: PropTypes.array,
  onApplied: PropTypes.func,
};
