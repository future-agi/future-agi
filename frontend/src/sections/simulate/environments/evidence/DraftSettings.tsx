import { useState } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, useWatch } from "react-hook-form";
import { z } from "zod";
import {
  Alert,
  Box,
  Checkbox,
  FormControlLabel,
  FormHelperText,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";

import Iconify from "src/components/iconify";
import type {
  EvidenceImportCaseApi,
  ManagementAPIErrorResponseApi,
} from "src/generated/api-contracts/api.schemas";
import {
  simulateApiHarnessEnvironmentsEvidenceImportsBodySuiteMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsItemMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsMax,
} from "src/generated/api-contracts/api.zod";
import {
  useCreateEvidenceImport,
  useDraftAllPending,
} from "src/api/simulate-environments/evidenceImports";
import { MONO_FONT } from "../workspace/contract/contract.constants";
import { EVIDENCE_COPY, errorText } from "./evidence.constants";
import PanelFooter from "./PanelFooter";
import {
  MAX_IMPORT_CASES,
  SETTINGS_COPY,
  STARTING_DATA,
  batchCount,
  draftCount,
} from "./importCopy";
import type {
  DatasetPicks,
  ErrorFeedPicks,
  FailingCasePicks,
  ObserveKind,
  ObservePicks,
  SourcePanelEnv,
  StartingData,
  TranscriptPicks,
} from "./sourcePanel";

type DraftSettingsProps = {
  env: SourcePanelEnv;
  allowProductionScenarios?: boolean;
  onCreated: (importId: string) => void;
  // To the pick step, in the drawer, with the picks kept.
  onBack: () => void;
  // The drawer's pinned footer, for Create.
  footer: HTMLElement | null;
} & (
  | { kind: ObserveKind; picks: ObservePicks }
  | { kind: "error_feed"; picks: ErrorFeedPicks }
  | { kind: "failing_case"; picks: FailingCasePicks }
  | { kind: "dataset"; picks: DatasetPicks }
  | { kind: "transcript"; picks: TranscriptPicks }
);

const SHOWN_IDS = 6;
const VARIATION_COUNTS = [1, 2, 3, 4, 5] as const;
const ERROR_FEED_REPRODUCE_TRIALS = 3;
const FAILING_CASE_REPRODUCE_TRIALS = 1;
const SUITE_CHARS = simulateApiHarnessEnvironmentsEvidenceImportsBodySuiteMax;
const MAX_TAGS = simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsMax;
const TAG_CHARS = simulateApiHarnessEnvironmentsEvidenceImportsBodyTagsItemMax;

const splitTags = (text: string) =>
  text
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);

const settingsSchema = z.object({
  startingData: z.custom<StartingData>(),
  variationsPerCase: z.number(),
  reproduce: z.boolean(),
  suite: z.string().trim(),
  tags: z
    .string()
    .transform(splitTags)
    .pipe(z.array(z.string().max(TAG_CHARS)).max(MAX_TAGS)),
  // Dataset rows: the person says they come from production, per import.
  production: z.boolean(),
});
type SettingsInput = z.input<typeof settingsSchema>;
type Settings = z.output<typeof settingsSchema>;

const shortId = (id: string) => (id.length > 16 ? id.slice(0, 8) : id);

// Why nothing of an import can be drafted, a line for each reason with how
// many cases it holds for; null when some wait to be drafted.
function notDraftable(cases?: EvidenceImportCaseApi[]): string[] | null {
  if (!cases?.length || cases.some((one) => one.status === "pending"))
    return null;
  const reasons = new Map<string, number>();
  cases.forEach((one) => {
    const why =
      one.status === "duplicate"
        ? SETTINGS_COPY.alreadyThere
        : one.reason.trim() || SETTINGS_COPY.noReason;
    reasons.set(why, (reasons.get(why) ?? 0) + 1);
  });
  return [...reasons].map(([why, n]) => `${n.toLocaleString("en-US")}: ${why}`);
}

// Draft settings: the step every Add scenarios panel ends in. It says what was
// picked, where the drafts go, and what drafting (plus any reproduce check)
// costs before anything is created. Its environment is the drawer's: never asked.
export default function DraftSettings(props: DraftSettingsProps) {
  const {
    env,
    kind,
    picks,
    onCreated,
    footer,
    allowProductionScenarios = true,
  } = props;
  const isDataset = props.kind === "dataset";
  const isErrorFeed = props.kind === "error_feed";
  const isFailingCase = props.kind === "failing_case";
  const supportsReproduce = isErrorFeed || isFailingCase;

  const [editingStarting, setEditingStarting] = useState(false);
  // The tests of an Insights topic are found by its name in the environment.
  const topic = "topic" in picks ? picks.topic : undefined;
  const { control, formState, handleSubmit, register, setValue } = useForm<
    SettingsInput,
    unknown,
    Settings
  >({
    mode: "onChange",
    resolver: zodResolver(settingsSchema),
    defaultValues: {
      startingData: "synthetic",
      variationsPerCase: 3,
      reproduce: supportsReproduce,
      suite: (topic?.name ?? "").slice(0, SUITE_CHARS),
      tags: "",
      production: false,
    },
  });
  const [startingData, variationsPerCase, reproduce, production] = useWatch({
    control,
    name: ["startingData", "variationsPerCase", "reproduce", "production"],
  });
  const { ref: suiteRef, ...suiteField } = register("suite");
  const { ref: tagsRef, ...tagsField } = register("tags");
  const create = useCreateEvidenceImport();
  // Why none of the picks can be drafted; another selection is the way on.
  const nothing = notDraftable(create.data?.cases);
  // Created, but drafting did not start: Retry starts it, never a second import.
  const createdId = nothing ? null : create.data?.id ?? null;
  const draft = useDraftAllPending(env.id);

  const effectiveVariations = isFailingCase ? variationsPerCase : 1;
  const drafts = draftCount(picks.count, null, effectiveVariations);
  const batches = batchCount(drafts);
  const trialsPerDraft = isErrorFeed
    ? ERROR_FEED_REPRODUCE_TRIALS
    : isFailingCase
      ? FAILING_CASE_REPRODUCE_TRIALS
      : 0;
  const totalReproduceTrials = reproduce ? drafts * trialsPerDraft : 0;

  const tagsInvalid = Boolean(formState.errors.tags);
  const overCap = drafts > MAX_IMPORT_CASES;

  const startDrafting = async (importId: string) => {
    try {
      await draft.mutateAsync(importId);
      onCreated(importId);
    } catch {
      // Shown below, with Retry.
    }
  };

  const submit = async (values: Settings) => {
    const settings = {
      envId: env.id,
      sourceKind: kind,
      startingData: values.startingData,
      suite: values.suite,
      tags: values.tags,
    };
    let body;
    if (props.kind === "dataset")
      body = {
        ...settings,
        datasetId: props.picks.datasetId,
        ids: props.picks.rowIds,
        selectedAllRows: props.picks.selectedAllRows,
        roles: props.picks.roles,
        production: allowProductionScenarios ? values.production : false,
      };
    else if (props.kind === "transcript")
      body = {
        ...settings,
        goal: "reproduce",
        transcripts: props.picks.transcripts,
        production: allowProductionScenarios ? props.picks.production : false,
      };
    else if (props.kind === "error_feed")
      body = {
        ...settings,
        projectId: props.picks.projectId,
        picks: props.picks.picks,
        reproduce: values.reproduce,
      };
    else if (props.kind === "failing_case")
      body = {
        ...settings,
        runId: props.picks.runId,
        scenarioKeys: props.picks.scenarioKeys,
        variationsPerCase: values.variationsPerCase,
        reproduce: values.reproduce,
      };
    else
      body = {
        ...settings,
        goal: "reproduce",
        projectId: props.picks.projectId,
        ids: props.picks.selection ? undefined : props.picks.ids,
        selection: props.picks.selection,
        ...(topic?.topic_id
          ? {
              topic: {
                topic_id: topic.topic_id,
                filters: topic.filters ?? "",
                ...(topic.source_ids ? { source_ids: topic.source_ids } : {}),
              },
            }
          : {}),
      };
    let created: Awaited<ReturnType<typeof create.mutateAsync>>;
    try {
      created = await create.mutateAsync(body);
    } catch {
      return;
    }
    // None waits to be drafted: asking for it would only be refused, and the
    // cases say themselves why.
    if (notDraftable(created.cases)) return;
    await startDrafting(created.id);
  };

  const busy = formState.isSubmitting || create.isPending || draft.isPending;
  const locked = busy || Boolean(createdId);
  // A failed start keeps the import; the server's reason goes under that line.
  const failure = draft.isError
    ? [
        SETTINGS_COPY.draftFailed,
        errorText(draft.error as ManagementAPIErrorResponseApi),
      ]
    : create.isError
      ? [errorText(create.error as ManagementAPIErrorResponseApi)]
      : null;

  return (
    <Stack sx={{ minHeight: 0 }}>
      <Stack spacing={2} sx={{ px: 2, py: 2 }}>
        {/* Once created, a new selection would be a second import: Retry only. */}
        <Selection
          {...props}
          variationsPerCase={effectiveVariations}
          locked={locked}
        />

        {isFailingCase ? (
          <Box>
            <Heading>{SETTINGS_COPY.variationsHeading}</Heading>
            <TextField
              select
              size="small"
              label={SETTINGS_COPY.variationsHeading}
              value={variationsPerCase}
              disabled={locked}
              onChange={(event) =>
                setValue("variationsPerCase", Number(event.target.value))
              }
              helperText={SETTINGS_COPY.variationsHelp}
              sx={{ minWidth: 220 }}
            >
              {VARIATION_COUNTS.map((n) => (
                <MenuItem key={n} value={n}>
                  {`${n} ${n === 1 ? "variation" : "variations"} per case`}
                </MenuItem>
              ))}
            </TextField>
          </Box>
        ) : null}

        {supportsReproduce ? (
          <Box>
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={reproduce}
                  disabled={locked}
                  onChange={(event) =>
                    setValue("reproduce", event.target.checked)
                  }
                />
              }
              label={SETTINGS_COPY.reproduceLabel}
            />
            <FormHelperText sx={{ mt: 0 }}>
              {reproduce
                ? SETTINGS_COPY.reproduceHelp(
                    trialsPerDraft,
                    totalReproduceTrials,
                  )
                : SETTINGS_COPY.reproduceSkipped}
            </FormHelperText>
          </Box>
        ) : null}

        {/* B2: Starting data collapses to one line unless the user opens it. */}
        {!isFailingCase ? (
          <Box>
            <Stack direction="row" alignItems="baseline" spacing={1}>
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {SETTINGS_COPY.startingSummary(
                  STARTING_DATA[startingData].label,
                )}
              </Typography>
              <Link
                component="button"
                type="button"
                variant="body2"
                disabled={locked}
                onClick={() => setEditingStarting((open) => !open)}
              >
                {editingStarting
                  ? SETTINGS_COPY.startingDone
                  : SETTINGS_COPY.startingChange}
              </Link>
            </Stack>
            {editingStarting ? (
              <TextField
                select
                size="small"
                fullWidth
                label={SETTINGS_COPY.startingLabel}
                value={startingData}
                disabled={locked}
                onChange={(event) =>
                  setValue("startingData", event.target.value as StartingData)
                }
                helperText={STARTING_DATA[startingData].detail}
                sx={{ mt: 1 }}
              >
                {(Object.keys(STARTING_DATA) as StartingData[]).map((key) => (
                  <MenuItem key={key} value={key}>
                    {STARTING_DATA[key].label}
                  </MenuItem>
                ))}
              </TextField>
            ) : null}
          </Box>
        ) : null}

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
              {...suiteField}
              inputRef={suiteRef}
              disabled={locked}
              inputProps={{ maxLength: SUITE_CHARS }}
              sx={{ flex: 1 }}
            />
            <TextField
              size="small"
              label={SETTINGS_COPY.tags}
              placeholder={SETTINGS_COPY.tagsPlaceholder}
              helperText={SETTINGS_COPY.tagsHelp}
              error={tagsInvalid}
              {...tagsField}
              inputRef={tagsRef}
              disabled={locked}
              sx={{ flex: 1 }}
            />
          </Stack>
        </Box>
        {isDataset ? (
          <Box>
            <FormControlLabel
              control={
                <Checkbox
                  checked={allowProductionScenarios ? production : false}
                  disabled={locked || !allowProductionScenarios}
                  onChange={(event) =>
                    setValue("production", event.target.checked)
                  }
                />
              }
              label={EVIDENCE_COPY.production}
            />
            <FormHelperText sx={{ mt: 0 }}>
              {allowProductionScenarios
                ? EVIDENCE_COPY.productionHelp
                : SETTINGS_COPY.productionDisabledHelp}
            </FormHelperText>
          </Box>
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
        {nothing ? (
          <Alert severity="info" role="alert" data-testid="nothing-to-draft">
            <Box>{SETTINGS_COPY.nothingToDraft(kind)}</Box>
            {nothing.map((line) => (
              <Box key={line}>{line}</Box>
            ))}
          </Alert>
        ) : null}
        {failure ? (
          <Alert severity="error" role="alert">
            {failure.map((line) => (
              <Box key={line}>{line}</Box>
            ))}
          </Alert>
        ) : null}
      </Stack>
      <PanelFooter slot={footer}>
        <LoadingButton
          size="small"
          variant="contained"
          color="primary"
          loading={busy}
          disabled={
            overCap || tagsInvalid || picks.count === 0 || Boolean(nothing)
          }
          onClick={() =>
            createdId ? startDrafting(createdId) : handleSubmit(submit)()
          }
          startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
        >
          {createdId ? SETTINGS_COPY.retry : SETTINGS_COPY.create(drafts)}
        </LoadingButton>
      </PanelFooter>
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
function Selection(
  props: DraftSettingsProps & { locked: boolean; variationsPerCase: number },
) {
  const { kind, picks, onBack, locked, variationsPerCase } = props;
  let ids: string[] = [];
  let scope: string | null = null;
  let label: string | undefined;
  if (props.kind === "dataset") {
    label = props.picks.datasetName;
  } else if (props.kind === "transcript") {
    ids = props.picks.names;
  } else if (props.kind === "error_feed") {
    ids = props.picks.issueIds;
    scope = SETTINGS_COPY.errorFeedScope(
      props.picks.projectName,
      props.picks.issueIds.length,
    );
  } else if (props.kind === "failing_case") {
    label = `Run #${props.picks.runNumber}`;
    ids = props.picks.scenarioNames;
    scope = SETTINGS_COPY.failingScope(
      props.picks.runNumber,
      variationsPerCase,
    );
  } else {
    ids = (props.picks.ids ?? []).map(shortId);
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
          {SETTINGS_COPY.selection(kind, picks.count, label)}
        </Typography>
        <Link
          component="button"
          type="button"
          variant="body2"
          disabled={locked}
          onClick={onBack}
        >
          {SETTINGS_COPY.changeSelection}
        </Link>
      </Stack>
      {ids.length ? (
        <Typography
          sx={{
            typography: "s3",
            fontFamily: props.kind === "failing_case" ? undefined : MONO_FONT,
            color: "text.secondary",
            mt: 0.25,
            wordBreak: "break-word",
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
