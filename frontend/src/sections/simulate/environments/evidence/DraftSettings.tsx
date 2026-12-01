import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import type { ManagementAPIErrorResponseApi } from "src/generated/api-contracts/api.schemas";
import {
  simulateApiHarnessEnvironmentsEvidenceImportsBodySuiteMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsItemMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsMax,
} from "src/generated/api-contracts/api.zod";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  useCreateEvidenceImport,
  useDraftAllPending,
} from "src/api/simulate-environments/evidenceImports";
import { EVIDENCE_DATASETS_KEY } from "src/api/simulate-environments/evidenceDatasets";
import { MONO_FONT } from "../workspace/contract/contract.constants";
import { focusRing } from "../buildDrawer/drawerStyles";
import { errorText } from "./evidence.constants";
import {
  GOALS,
  MAX_IMPORT_CASES,
  SETTINGS_COPY,
  STARTING_DATA,
  batchCount,
  draftCount,
} from "./importCopy";
import type { GoalOption } from "./importCopy";
import type {
  DatasetPicks,
  DraftGoal,
  ObserveKind,
  ObservePicks,
  SourcePanelEnv,
  StartingData,
  TranscriptPicks,
} from "./sourcePanel";

type DraftSettingsProps = {
  env: SourcePanelEnv;
  onCreated: (importId: string) => void;
  // To the pick step, in the drawer, with the picks kept.
  onBack: () => void;
} & (
  | { kind: ObserveKind; picks: ObservePicks }
  | { kind: "dataset"; picks: DatasetPicks }
  | { kind: "transcript"; picks: TranscriptPicks }
);

const SHOWN_IDS = 6;
const SUITE_CHARS = simulateApiHarnessEnvironmentsEvidenceImportsBodySuiteMax;
const MAX_TAGS = simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsMax;
const TAG_CHARS = simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsItemMax;

const splitTags = (text: string) =>
  text
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);

// Draft settings: the step every Add scenarios panel ends in. It says what was
// picked, what to draft and where the drafts go, and what drafting costs,
// before anything is created. Its environment is the drawer's: never asked.
export default function DraftSettings(props: DraftSettingsProps) {
  const { env, kind, picks, onCreated, onBack } = props;
  const isDataset = props.kind === "dataset";
  const [goal, setGoal] = useState<DraftGoal>("reproduce");
  const [startingData, setStartingData] = useState<StartingData>("synthetic");
  const [suite, setSuite] = useState("");
  const [tags, setTags] = useState("");
  // Created, but drafting did not start: Retry starts it, never a second import.
  const [createdId, setCreatedId] = useState<string | null>(null);
  const create = useCreateEvidenceImport();
  const draft = useDraftAllPending(env.id);

  // A dataset row is a request, not a recording: one scenario each, no goal.
  const goalOption = isDataset ? null : GOALS.find((one) => one.id === goal)!;
  const drafts = draftCount(picks.count, isDataset ? null : goal);
  const batches = batchCount(drafts);
  const tagList = splitTags(tags);
  const tagsInvalid =
    tagList.length > MAX_TAGS || tagList.some((tag) => tag.length > TAG_CHARS);
  const overCap = drafts > MAX_IMPORT_CASES;

  const startDrafting = async (importId: string) => {
    try {
      await draft.mutateAsync(importId);
      onCreated(importId);
    } catch {
      // Shown below, with Retry.
    }
  };

  const submit = async () => {
    if (createdId) return startDrafting(createdId);
    const settings = {
      envId: env.id,
      sourceKind: kind,
      startingData,
      suite: suite.trim(),
      tags: tagList,
    };
    let body;
    if (props.kind === "dataset")
      body = {
        ...settings,
        datasetId: props.picks.datasetId,
        ids: props.picks.rowIds,
        selectedAllRows: props.picks.selectedAllRows,
        roles: props.picks.roles,
      };
    else if (props.kind === "transcript")
      body = {
        ...settings,
        goal,
        transcripts: props.picks.transcripts,
        production: props.picks.production,
      };
    else
      body = {
        ...settings,
        goal,
        projectId: props.picks.projectId,
        ids: props.picks.selection ? undefined : props.picks.ids,
        selection: props.picks.selection,
      };
    let created: { id: string };
    try {
      created = await create.mutateAsync(body);
    } catch {
      return;
    }
    setCreatedId(created.id);
    await startDrafting(created.id);
  };

  const busy = create.isPending || draft.isPending;
  const failure = draft.isError
    ? SETTINGS_COPY.draftFailed
    : create.isError
      ? errorText(create.error as ManagementAPIErrorResponseApi)
      : null;

  return (
    <Stack sx={{ minHeight: 0 }}>
      <Stack spacing={2} sx={{ px: 2, py: 2 }}>
        <Selection {...props} />
        {goalOption ? (
          <GoalCards value={goal} onChange={setGoal} disabled={busy} />
        ) : null}
        <Box>
          <Heading>{SETTINGS_COPY.startingHeading}</Heading>
          <TextField
            select
            size="small"
            fullWidth
            label={SETTINGS_COPY.startingLabel}
            value={startingData}
            disabled={busy}
            onChange={(event) =>
              setStartingData(event.target.value as StartingData)
            }
            helperText={STARTING_DATA[startingData].detail}
          >
            {(Object.keys(STARTING_DATA) as StartingData[]).map((key) => (
              <MenuItem key={key} value={key}>
                {STARTING_DATA[key].label}
              </MenuItem>
            ))}
          </TextField>
        </Box>
        <Box>
          <Heading>{SETTINGS_COPY.whereHeading}</Heading>
          <Typography sx={{ typography: "s1", color: "text.secondary", mb: 1 }}>
            {SETTINGS_COPY.into(env.name)}
          </Typography>
          <Stack direction="row" spacing={1.5}>
            <TextField
              size="small"
              label={SETTINGS_COPY.suite}
              placeholder={SETTINGS_COPY.suitePlaceholder}
              helperText={SETTINGS_COPY.suiteHelp}
              value={suite}
              disabled={busy}
              inputProps={{ maxLength: SUITE_CHARS }}
              onChange={(event) => setSuite(event.target.value)}
              sx={{ flex: 1 }}
            />
            <TextField
              size="small"
              label={SETTINGS_COPY.tags}
              placeholder={SETTINGS_COPY.tagsPlaceholder}
              helperText={SETTINGS_COPY.tagsHelp}
              error={tagsInvalid}
              value={tags}
              disabled={busy}
              onChange={(event) => setTags(event.target.value)}
              sx={{ flex: 1 }}
            />
          </Stack>
        </Box>
        {props.kind === "dataset" ? (
          <ProductionLine picks={props.picks} />
        ) : null}
      </Stack>

      <Stack
        spacing={1}
        sx={{ px: 2, py: 1.5, borderTop: "1px solid", borderColor: "divider" }}
      >
        {overCap ? (
          <Alert severity="error">{SETTINGS_COPY.overCap}</Alert>
        ) : batches > 1 ? (
          <Alert severity="warning">
            {SETTINGS_COPY.batches(kind, picks.count, drafts, batches)}
          </Alert>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {SETTINGS_COPY.batches(kind, picks.count, drafts, batches)}
          </Typography>
        )}
        {failure ? (
          <Alert severity="error" role="alert">
            {failure}
          </Alert>
        ) : null}
        <Stack direction="row" justifyContent="flex-end" spacing={1}>
          <Button
            size="small"
            onClick={onBack}
            disabled={busy || Boolean(createdId)}
            sx={{ color: "text.secondary", mr: "auto" }}
          >
            {SETTINGS_COPY.back}
          </Button>
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            loading={busy}
            disabled={overCap || tagsInvalid || picks.count === 0}
            onClick={submit}
            startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
          >
            {createdId
              ? SETTINGS_COPY.retry
              : SETTINGS_COPY.create(drafts, goalOption)}
          </LoadingButton>
        </Stack>
      </Stack>
    </Stack>
  );
}

function Heading({ children }: { children: string }) {
  return (
    <Typography
      sx={{ typography: "s1", fontWeight: "fontWeightSemiBold", mb: 0.75 }}
    >
      {children}
    </Typography>
  );
}

// What was picked, with a way back to the picks.
function Selection(props: DraftSettingsProps) {
  const { kind, picks, onBack } = props;
  let ids: string[] = [];
  let scope: string | null = null;
  // A dataset row's id means nothing to a person: its count and dataset say it.
  if (props.kind === "transcript") ids = props.picks.names;
  else if (props.kind !== "dataset") {
    ids = props.picks.ids ?? [];
    scope = SETTINGS_COPY.observeScope({
      projectName: props.picks.projectName,
      kind,
      everyMatching: Boolean(props.picks.selection),
      simulated: Boolean(props.picks.simulated),
    });
  }
  const more = picks.count - Math.min(ids.length, SHOWN_IDS);
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        px: 1.5,
        py: 1,
      }}
    >
      <Stack direction="row" alignItems="baseline" spacing={1}>
        <Typography
          sx={{ typography: "s1", fontWeight: "fontWeightSemiBold", flex: 1 }}
        >
          {SETTINGS_COPY.selection(
            kind,
            picks.count,
            props.kind === "dataset" ? props.picks.datasetName : undefined,
          )}
        </Typography>
        <Link component="button" type="button" variant="body2" onClick={onBack}>
          {SETTINGS_COPY.changeSelection}
        </Link>
      </Stack>
      {ids.length ? (
        <Typography
          sx={{
            typography: "s3",
            fontFamily: MONO_FONT,
            color: "text.secondary",
            mt: 0.25,
            wordBreak: "break-all",
          }}
        >
          {ids.slice(0, SHOWN_IDS).join(", ")}
          {more > 0 ? ` ${SETTINGS_COPY.moreIds(more)}` : ""}
        </Typography>
      ) : null}
      {scope ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
          {scope}
        </Typography>
      ) : null}
    </Box>
  );
}

function GoalCards({
  value,
  onChange,
  disabled,
}: {
  value: DraftGoal;
  onChange: (goal: DraftGoal) => void;
  disabled: boolean;
}) {
  return (
    <Box>
      <Heading>{SETTINGS_COPY.goalHeading}</Heading>
      <Stack
        spacing={0.75}
        role="radiogroup"
        aria-label={SETTINGS_COPY.goalHeading}
      >
        {GOALS.map((goal: GoalOption) => {
          const off = Boolean(goal.later) || disabled;
          const checked = value === goal.id;
          return (
            <ButtonBase
              key={goal.id}
              role="radio"
              aria-checked={checked}
              aria-disabled={off}
              aria-label={goal.label}
              disabled={off}
              onClick={() => onChange(goal.id as DraftGoal)}
              sx={{
                display: "block",
                textAlign: "left",
                border: "1px solid",
                borderColor: checked ? "text.primary" : "divider",
                borderRadius: 1,
                px: 1.5,
                py: 1,
                opacity: goal.later ? 0.5 : 1,
                "&.Mui-focusVisible": focusRing,
              }}
            >
              <Typography
                sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}
              >
                {goal.label}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {SETTINGS_COPY.keepsMakes(goal)}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {goal.later
                  ? SETTINGS_COPY.comesLater
                  : SETTINGS_COPY.needs(goal)}
              </Typography>
            </ButtonBase>
          );
        })}
      </Stack>
    </Box>
  );
}

// A dataset's production tag decides regression tests; anyone who may edit
// the dataset can set it here.
function ProductionLine({ picks }: { picks: DatasetPicks }) {
  const { role } = useAuthContext() as unknown as { role: string };
  const queryClient = useQueryClient();
  const [tagged, setTagged] = useState(picks.isProduction);
  const tag = useMutation({
    meta: { errorHandled: true },
    mutationFn: () =>
      axios.put(endpoints.develop.updateDataset(picks.datasetId), {
        is_production: true,
      }),
    onSuccess: () => {
      setTagged(true);
      queryClient.invalidateQueries({ queryKey: [EVIDENCE_DATASETS_KEY] });
    },
  });
  const canTag = Boolean(RolePermission.DATASETS[PERMISSIONS.UPDATE][role]);
  if (tagged)
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {SETTINGS_COPY.production}
      </Typography>
    );
  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={1} alignItems="baseline">
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {SETTINGS_COPY.notProduction}
        </Typography>
        {canTag ? (
          <Link
            component="button"
            type="button"
            variant="body2"
            disabled={tag.isPending}
            onClick={() => tag.mutate()}
          >
            {SETTINGS_COPY.tagProduction(picks.datasetName)}
          </Link>
        ) : null}
      </Stack>
      {tag.isError ? (
        <Typography sx={{ typography: "s3", color: "error.main" }}>
          {SETTINGS_COPY.tagFailed}
        </Typography>
      ) : null}
    </Stack>
  );
}
