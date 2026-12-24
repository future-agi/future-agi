import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useSnackbar } from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import { useEvalVersions } from "src/sections/evals/hooks/useEvalVersions";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Section from "src/components/section";
import axios, { endpoints } from "src/utils/axios";
import {
  editableCopyOf,
  useCustomPrices,
  useImprove,
  useRefreshAgreement,
} from "./alignmentApi";
import ImproveResult from "./ImproveResult";
import ImproveCandidates from "./ImproveCandidates";
import {
  COPY_INSTRUCTIONS,
  copyNameOf,
  draftConfirm,
  improveConfirm,
  savedToast,
  splitReason,
} from "./agreementModel";

// The sentence the server sent (a 400 names where to add a model), else a
// plain one; never an object.
const improveErrorOf = (e, fallback = "Improve could not run. Try again.") => {
  const sent =
    e?.result ??
    e?.response?.data?.result ??
    e?.response?.data?.detail ??
    e?.message;
  return typeof sent === "string" && sent ? sent : fallback;
};

const tabular = { fontVariantNumeric: "tabular-nums" };

/**
 * Improve judge (W7-SCOPE §7 B2) on one label source: seeded split, rule-
 * based candidate edits from the drafting rows, the draft and the current
 * definition scored on the labelled rows, Save as v<N+1>. A reference-kind
 * built-in first gets an editable copy (`<name>_aligned`, reused once made).
 * "Current" is the version the eval scores with now (its default one), so a
 * second round starts from what the first saved, unless it was rolled back.
 */
const ImproveJudgePanel = ({
  templateId,
  templateName,
  mode,
  editableCopy,
  report,
}) => {
  const queryClient = useQueryClient();
  const refreshAgreement = useRefreshAgreement();
  const { enqueueSnackbar } = useSnackbar();
  const { customPrices, refresh: refreshPrices } = useCustomPrices();
  const [target, setTarget] = useState(() =>
    mode === "improve"
      ? { id: templateId, name: templateName }
      : editableCopy
        ? { id: editableCopy.id, name: editableCopy.name }
        : null,
  );
  const [copyError, setCopyError] = useState(null);
  // The server's own sentence when Improve cannot run (for example, no model
  // is configured for the judge).
  const [improveError, setImproveError] = useState(null);
  const [share, setShare] = useState("");
  const [seed, setSeed] = useState("");
  const [plan, setPlan] = useState(null);
  const [ticked, setTicked] = useState(() => new Set());
  const [result, setResult] = useState(null);
  // The step 3 confirm: `{instructions?}` while open (an edited draft
  // carries its text), null when closed.
  const [confirm, setConfirm] = useState(null);
  // Draft candidates spends judge calls and a writer call: confirmed first.
  const [draftConfirmOpen, setDraftConfirmOpen] = useState(false);
  const [saved, setSaved] = useState(null);
  const [saving, setSaving] = useState(false);
  const [draftText, setDraftText] = useState("");
  const improve = useImprove(target?.id);
  // The page's own versions read (useEvalVersions: one query per template).
  const { data: versionsData } = useEvalVersions(target?.id);
  const nextVersion = versionsData
    ? Math.max(
        0,
        ...(versionsData.versions ?? []).map((v) => v.version_number ?? 0),
      ) + 1
    : null;
  // The version it scores with now: the flagged default, else the newest.
  const liveVersion =
    (versionsData?.versions ?? []).find((v) => v.is_default)?.version_number ??
    (nextVersion > 1 ? nextVersion - 1 : null);
  // Another version became the current one after the draft was scored: saving
  // this draft would drop it, so it is scored again.
  const movedTo =
    result?.current?.version != null &&
    liveVersion != null &&
    !saved &&
    liveVersion !== result.current.version
      ? liveVersion
      : null;
  const reason = splitReason(share, seed);
  const n = report.n ?? (report.labelled_rows ?? []).length;
  // The judge of the current definition (its default version's).
  const currentJudge =
    result?.current?.judge_model ??
    plan?.current?.judge_model ??
    report.judge_model;
  const base = {
    source_key: report.source_key,
    source_template_id: templateId,
    draft_share: Number(share),
    seed,
  };
  const edits = useMemo(
    () =>
      (plan?.candidates ?? [])
        .filter((c, i) => ticked.has(i))
        .map((c) => ({
          kind: c.kind,
          clause: c.clause,
          from: c.from,
          source: c.source,
        })),
    [plan, ticked],
  );

  const makeCopy = async () => {
    setCopyError(null);
    try {
      const copy = await editableCopyOf({
        templateName,
        outputType: report.source?.output_type,
        model: report.judge_model,
      });
      setTarget({ id: copy.id, name: copy.name });
      // The tuned-judge check finds the copy in the agreement answer.
      if (!copy.existed) refreshAgreement();
    } catch (e) {
      setCopyError(e?.message ?? e?.result ?? "Couldn't make the copy");
    }
  };
  const draftPlan = async () => {
    setDraftConfirmOpen(false);
    setResult(null);
    setTicked(new Set());
    setImproveError(null);
    try {
      setPlan(await improve.mutateAsync(base));
    } catch (e) {
      setImproveError(improveErrorOf(e));
    }
  };
  const score = async (instructions) => {
    setConfirm(null);
    setImproveError(null);
    try {
      const next = await improve.mutateAsync({
        ...base,
        edits,
        ...(instructions ? { instructions } : {}),
      });
      setResult(next);
      setDraftText(next?.draft?.instructions ?? "");
      setSaved(null);
    } catch (e) {
      setImproveError(improveErrorOf(e));
    }
  };
  const save = async () => {
    const draft = result.draft.instructions;
    setSaving(true);
    try {
      // A version copies the stored definition, and runs read its rule_prompt,
      // so the draft is stored first (is_draft: only the POST makes a version).
      await axios.put(endpoints.develop.eval.updateEvalTemplate(target.id), {
        instructions: draft,
        is_draft: true,
      });
      const { data } = await axios.post(
        endpoints.develop.eval.createEvalVersion(target.id),
        {
          criteria: draft,
          model: currentJudge,
          config_snapshot: {
            rule_prompt: draft,
            model: currentJudge,
            aligned_on: {
              source_key: report.source_key,
              split: result.split,
              before: result.before,
              after: result.after,
              ...(result.current?.version
                ? { from_version: result.current.version }
                : {}),
              // The server drops a record that an earlier version holds.
              saved_at: new Date().toISOString(),
            },
          },
        },
      );
      const v = data?.result?.version_number;
      setSaved({ version: v });
      queryClient.invalidateQueries({
        queryKey: ["evals", "versions", target.id],
      });
      // The saved version is the current one now.
      refreshAgreement();
      enqueueSnackbar(savedToast(target.name, v), { variant: "success" });
    } catch (e) {
      enqueueSnackbar(
        improveErrorOf(e, "The version could not be saved. Try again."),
        { variant: "error" },
      );
    } finally {
      // The stored definition may have changed even when the version failed.
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", target.id],
      });
      setSaving(false);
    }
  };

  if (!mode) return null;
  if (!target)
    return (
      <Section variant="panel" title="Improve judge" data-testid="w7-improve">
        <Stack gap={1}>
          <Button
            variant="outlined"
            size="small"
            onClick={makeCopy}
            sx={{ alignSelf: "flex-start" }}
            data-testid="w7-make-copy"
          >
            Make an editable copy to improve
          </Button>
          <Typography typography="s3" color="text.secondary">
            {templateName} is a built-in rule. The copy{" "}
            {copyNameOf(templateName)} reads “{COPY_INSTRUCTIONS}” with the same
            judge, and you improve that.
          </Typography>
          {copyError ? (
            <Alert severity="error">{String(copyError)}</Alert>
          ) : null}
        </Stack>
      </Section>
    );

  return (
    <Section
      variant="panel"
      title={`Improve judge · ${target.name}`}
      data-testid="w7-improve"
    >
      <Stack gap={1.5}>
        <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
          <Typography typography="s2">Draft from</Typography>
          <TextField
            size="small"
            type="number"
            value={share}
            onChange={(e) => setShare(e.target.value)}
            inputProps={{
              "aria-label": "Draft share %",
              "data-testid": "w7-share",
            }}
            sx={{ width: 80 }}
          />
          <Typography typography="s2">
            % of the labelled rows, check on the rest · seed
          </Typography>
          <TextField
            size="small"
            value={seed}
            onChange={(e) => setSeed(e.target.value)}
            inputProps={{ "aria-label": "Seed", "data-testid": "w7-seed" }}
            sx={{ width: 80 }}
          />
          <Tooltip title={reason ?? ""}>
            <span>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={Boolean(reason) || improve.isPending}
                onClick={() => setDraftConfirmOpen(true)}
                data-testid="w7-draft"
              >
                Draft candidates
              </Button>
            </span>
          </Tooltip>
        </Stack>
      {improveError ? (
        <Alert severity="error" data-testid="w7-improve-error">
          {improveError}
        </Alert>
      ) : null}
      {reason ? (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="w7-split-reason"
        >
          {reason}
        </Typography>
      ) : null}
      {plan ? (
        <Stack gap={1}>
          <Typography typography="s2" sx={tabular} data-testid="w7-split-line">
            Drafting from {plan.split.draft_rows.length} rows · checking on{" "}
            {plan.split.check_rows.length} rows the draft never sees
          </Typography>
          {plan.current?.from_saved ? (
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="w7-improve-current"
            >
              Starts from v{plan.current.version}, the version {target.name}{" "}
              scores with now (judge {plan.current.judge_model}).
            </Typography>
          ) : null}
          <Typography typography="s3" color="text.secondary">
            Suggested edits from {plan.split.draft_rows.length} labels and{" "}
            {plan.draft_notes} reviewer{" "}
            {plan.draft_notes === 1 ? "note" : "notes"} · edit before publishing
          </Typography>
          <ImproveCandidates
            candidates={plan.candidates}
            ticked={ticked}
            onTick={setTicked}
            edits={edits}
          />
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!edits.length || improve.isPending}
            onClick={async () => {
              await refreshPrices();
              setConfirm({});
            }}
            sx={{ alignSelf: "flex-start" }}
            data-testid="w7-score-draft"
          >
            Score the draft
          </Button>
        </Stack>
      ) : null}
      {result?.after ? (
        <Stack gap={0.5} data-testid="w7-improve-result">
          <ImproveResult result={result} source={report.source} />
          <TextField
            multiline
            minRows={3}
            size="small"
            label="Draft instructions"
            value={draftText}
            onChange={(e) => setDraftText(e.target.value)}
            inputProps={{ "data-testid": "w7-draft-text" }}
            sx={{ mt: 1 }}
          />
          {draftText.trim() &&
          draftText.trim() !== result.draft.instructions ? (
            <Button
              size="small"
              variant="outlined"
              onClick={async () => {
                await refreshPrices();
                setConfirm({ instructions: draftText.trim() });
              }}
              sx={{ alignSelf: "flex-start" }}
              data-testid="w7-score-edited"
            >
              Score the edited draft
            </Button>
          ) : null}
          {movedTo ? (
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="w7-improve-moved"
            >
              v{movedTo} became the current version after this draft was scored.
              Score the draft again to build on v{movedTo}.
            </Typography>
          ) : null}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={
              saving ||
              Boolean(saved) ||
              Boolean(movedTo) ||
              draftText.trim() !== result.draft.instructions
            }
            onClick={save}
            sx={{ alignSelf: "flex-start" }}
            data-testid="w7-save-version"
          >
            {saved
              ? `Saved v${saved.version}`
              : nextVersion
                ? `Save as v${nextVersion}`
                : "Save as a new version"}
          </Button>
        </Stack>
      ) : null}
      <ClosableDialog
        open={draftConfirmOpen}
        onClose={() => setDraftConfirmOpen(false)}
      >
        <DialogTitle>Draft candidates</DialogTitle>
        <DialogContent>
          <Typography typography="s1" data-testid="w7-draft-confirm">
            {draftConfirm(n, currentJudge, customPrices)}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDraftConfirmOpen(false)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            onClick={draftPlan}
            data-testid="w7-draft-go"
          >
            Draft
          </Button>
        </DialogActions>
      </ClosableDialog>
      <ClosableDialog open={Boolean(confirm)} onClose={() => setConfirm(null)}>
        <DialogTitle>
          {confirm?.instructions ? "Score the edited draft" : "Score the draft"}
        </DialogTitle>
        <DialogContent>
          <Typography typography="s1" data-testid="w7-improve-confirm">
            {improveConfirm(n, currentJudge, customPrices)}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirm(null)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            onClick={() => score(confirm?.instructions)}
            data-testid="w7-improve-go"
          >
            Score
          </Button>
        </DialogActions>
      </ClosableDialog>
      </Stack>
    </Section>
  );
};

ImproveJudgePanel.propTypes = {
  templateId: PropTypes.string.isRequired,
  templateName: PropTypes.string,
  mode: PropTypes.oneOf(["improve", "copy", null]),
  editableCopy: PropTypes.object,
  report: PropTypes.object.isRequired,
};

export default ImproveJudgePanel;
