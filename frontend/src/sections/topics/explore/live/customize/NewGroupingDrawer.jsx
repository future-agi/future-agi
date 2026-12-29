import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Chip,
  LinearProgress,
  Radio,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  capitalised,
  errorMessage,
  unitWords,
  useCreateLens,
  useLensGroupsPreview,
  useLensPreview,
  useSetupPreview,
} from "../../api/configApi";
import { creditsAsUsd, estimateAsUsd } from "../creditUnit";
import { useLiveRead } from "../liveApi";
import CustomizeDrawer from "./CustomizeDrawer";
import { CountBars, InfoTip, StepHeading } from "./customizeParts";
import {
  EXAMPLES,
  GROUPING_PICKS,
  PREVIEW_SAMPLE,
  attributePicks,
  createdText,
  groupingBody,
  groupingName,
  groupingPicks,
  picksRead,
  previewGroups,
  seedLabels,
  splitAttribute,
} from "./lensModel";

// New grouping: (1) what to group by, a starting pick or your own words,
// (2) whether Topics finds the groups or uses your list, (3) a preview on a
// sample of the project's units, with real examples on demand. Create
// grouping adds it to Group by and sorts this week first, then the rest of
// the last 30 days. A preview reads units with the model and shares an
// hourly limit, so it runs when asked, never as you type. An attribute pick
// splits by the attribute's values instead: one group per value, with no
// model. Examples are units the preview put in its groups.

const MAX_LABELS = 20;
const MAX_LABEL = 60;
// How the groups are found: Topics names them, or they are your list.
const modes = (many) => [
  {
    id: "auto",
    label: "Find groups for me",
    note: `Topics reads ${many} and names the groups.`,
  },
  {
    id: "list",
    label: "Use my list",
    note: "You type the groups. Anything else goes to Other.",
  },
];
const card = (on) => ({
  display: "flex",
  alignItems: "center",
  gap: 1,
  px: 1.5,
  py: 1,
  border: 1,
  borderRadius: "8px",
  borderColor: on ? "text.secondary" : "divider",
  bgcolor: on ? "action.selected" : "transparent",
  textAlign: "left",
  justifyContent: "flex-start",
  typography: "s1",
});

function ChipBox({ chips, onChange, many }) {
  const [draft, setDraft] = useState("");
  const add = () => {
    const label = draft.trim().slice(0, MAX_LABEL);
    if (!label || chips.length >= MAX_LABELS) return;
    if (!chips.some((c) => c.toLowerCase() === label.toLowerCase()))
      onChange([...chips, label]);
    setDraft("");
  };
  return (
    <Box
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 0.75,
        p: 1,
        border: 1,
        borderColor: "divider",
        borderRadius: "8px",
      }}
      title={`Each group becomes a topic. ${many} that match none of them go to Other.`}
    >
      {chips.map((chip) => (
        <Chip
          key={chip}
          size="small"
          variant="outlined"
          label={chip}
          onDelete={() => onChange(chips.filter((c) => c !== chip))}
        />
      ))}
      <Box
        component="input"
        value={draft}
        placeholder={
          chips.length
            ? "Add a group and press Enter"
            : "Type a group name and press Enter"
        }
        aria-label="Add a group"
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if ((event.key === "Enter" || event.key === ",") && draft.trim()) {
            event.preventDefault();
            add();
          } else if (event.key === "Backspace" && !draft && chips.length) {
            onChange(chips.slice(0, -1));
          }
        }}
        sx={{
          flex: 1,
          minWidth: 160,
          border: 0,
          outline: 0,
          bgcolor: "transparent",
          color: "text.primary",
          typography: "s1",
        }}
      />
    </Box>
  );
}
ChipBox.propTypes = {
  chips: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
  many: PropTypes.string.isRequired,
};

// What a preview read: its question, mode, list and attribute.
const previewKey = (question, mode, labels, attribute) =>
  JSON.stringify([question.trim(), mode, labels, attribute ?? null]);

export default function NewGroupingDrawer({
  projectId,
  config,
  onCreated,
  onClose,
}) {
  const units = unitWords(config);
  // The first pick on screen is chosen when the drawer opens; its preview
  // runs only once asked for (a preview reads a sample).
  const first = GROUPING_PICKS[0];
  const [pick, setPick] = useState(first.id);
  // You chose a pick, previewed or wrote your own: the selection is yours
  // and stays, even if the data then leaves that pick out.
  const [touched, setTouched] = useState(false);
  const [own, setOwn] = useState(false);
  const [question, setQuestion] = useState(first.question);
  const [name, setName] = useState(first.name);
  const [mode, setMode] = useState("auto");
  const [chips, setChips] = useState([]);
  const [previewId, setPreviewId] = useState(null);
  // What the preview read (question, mode and list): Create waits for a
  // finished preview of what it would create.
  const [previewedFor, setPreviewedFor] = useState(null);
  const [previewError, setPreviewError] = useState("");
  // The groups or list changed after a preview: it no longer shows them.
  const [stale, setStale] = useState(false);
  const [examples, setExamples] = useState(null);
  // Which examples come next, and why they could not be read: said under
  // the preview, which stays as it was.
  const [examplesPage, setExamplesPage] = useState(0);
  const [examplesError, setExamplesError] = useState("");
  const [error, setError] = useState("");
  const groups = useLensGroupsPreview();
  const sample = useLensPreview();
  const create = useCreateLens();
  const preview = useSetupPreview(previewId);
  const pricing = useLiveRead("pricing", { project_id: projectId });
  // The read Group by started as it opened, when it did: the same window.
  const [picksScope] = useState(() => picksRead(projectId));
  const split = useLiveRead("suggestions", picksScope);
  // The attribute picks are on their way: two places (the most there can
  // be) hold them meanwhile, so the picks above don't move when they come;
  // a place no pick fills closes.
  const picksPending = split.isLoading;
  const picks = [
    ...groupingPicks(split.data, touched ? pick : null),
    ...attributePicks(split.data),
  ];
  // The data can leave out the opening pick (it makes a single group):
  // open on the first pick still on screen instead, so the selection is
  // always one you can see.
  const firstShown = picks[0] ?? null;
  const pickShown = picks.some((item) => item.id === pick);
  useEffect(() => {
    if (touched || !split.data || pickShown) return;
    setPick(firstShown?.id ?? null);
    setQuestion(firstShown?.question ?? "");
    setName(firstShown?.name ?? "");
  }, [touched, split.data, pickShown, firstShown]);
  const asked = question.trim();
  const listEmpty = mode === "list" && !chips.length;
  const ready = Boolean(asked) && !listEmpty;
  const title = name.trim() || groupingName(asked);
  // An attribute pick splits by the attribute's values while Topics finds
  // the groups; your own words or your list never do.
  const chosen = own ? null : picks.find((item) => item.id === pick);
  const attribute = splitAttribute(chosen, mode);
  const runPreview = async (next = {}) => {
    const q = (next.question ?? asked).trim();
    const m = next.mode ?? mode;
    const list = next.chips ?? chips;
    const labels = m === "list" ? list : [];
    const split = next.attribute !== undefined ? next.attribute : attribute;
    if (!q || (m === "list" && !labels.length)) return;
    setTouched(true);
    setPreviewError("");
    setExamples(null);
    setExamplesPage(0);
    setExamplesError("");
    setStale(false);
    try {
      const started = await groups.mutateAsync({
        ...groupingBody({
          projectId,
          question: q,
          mode: m,
          chips: list,
          attribute: split,
        }),
        name: (next.name ?? title) || groupingName(q),
      });
      if (!started?.preview_id) throw new Error("No preview was returned.");
      setPreviewId(started.preview_id);
      setPreviewedFor(previewKey(q, m, labels, split));
    } catch (err) {
      setPreviewError(errorMessage(err, "Could not start the preview."));
    }
  };
  const choose = (item) => {
    setTouched(true);
    setPick(item.id);
    setOwn(false);
    setQuestion(item.question);
    setName(item.name);
    runPreview({
      question: item.question,
      name: item.name,
      attribute: splitAttribute(item, mode),
    });
  };
  // Examples are units the finished preview put in its groups, each with
  // its group: read with no model, so they work wherever the preview did.
  const showExamples = async () => {
    setExamplesError("");
    try {
      const result = await sample.mutateAsync({
        ...groupingBody({ projectId, question: asked, mode, chips }),
        sample_size: EXAMPLES,
        preview_id: previewId,
        page: examplesPage,
      });
      setExamples(result?.rows ?? []);
      setExamplesPage((page) => page + 1);
    } catch (err) {
      setExamplesError(errorMessage(err, "Could not read examples."));
    }
  };
  const submit = async () => {
    if (!ready || create.isPending) return;
    setError("");
    try {
      const result = await create.mutateAsync({
        ...groupingBody({
          projectId,
          question: asked,
          mode,
          chips,
          attribute,
        }),
        name: title,
      });
      enqueueSnackbar(createdText(title), { variant: "success" });
      onCreated?.(result?.lens_id ?? null);
      onClose();
    } catch (err) {
      setError(errorMessage(err, "Could not create the grouping."));
    }
  };
  const found = previewGroups(preview.data);
  const running =
    groups.isPending ||
    (Boolean(previewId) && (preview.data?.status ?? "running") === "running");
  const billed = Boolean(pricing.data?.billed);
  const startCredits = preview.data?.estimate?.credits_30_days;
  const per1k = pricing.data?.per_1k?.topics?.fast;
  // The models refuse this install: the preview says why with no retry,
  // and Create waits, as the grouping would sort with the same models.
  const noModel =
    preview.data?.status === "failed" &&
    preview.data?.error_code === "no_model";
  // No unit read holds the attribute: its grouping would have no group but
  // Other, so the preview says so with no retry, and Create stays off.
  const noValues =
    preview.data?.status === "failed" &&
    preview.data?.error_code === "no_values";
  const failedText =
    (noModel || noValues) && preview.data.error
      ? preview.data.error
      : "The preview could not finish. Try again.";
  // An attribute split counts its values, as its pick does ("· 4 values"):
  // Other, the units with none, shows as a bar but is not a value.
  const counted = attribute
    ? found.filter((g) => !/^other$/i.test(g.name?.trim() ?? "")).length
    : found.length;
  // You see a preview before anything is created: a grouping that could
  // not be previewed would only fail once created.
  const previewed =
    Boolean(previewId) &&
    preview.data?.status === "done" &&
    previewedFor ===
      previewKey(asked, mode, mode === "list" ? chips : [], attribute);
  let createTip = "Pick a grouping first";
  if (noModel)
    createTip = "This grouping sorts with a model, and none can be reached";
  else if (noValues)
    createTip = "No values of this attribute to make groups from";
  else if (ready && !previewed)
    createTip =
      "Preview the grouping first: it is created once you have seen its groups";
  else if (ready) createTip = `Adds “${title}” to Group by`;

  let shown;
  if (!asked && mode === "auto")
    shown = (
      <Typography variant="s1" color="text.secondary">
        Pick a grouping to preview
      </Typography>
    );
  else if (listEmpty)
    shown = (
      <Typography variant="s1" color="text.secondary">
        Add a group to preview
      </Typography>
    );
  else if (previewError || preview.data?.status === "failed")
    shown = <Alert severity="warning">{previewError || failedText}</Alert>;
  else if (running)
    shown = (
      <Stack gap={1} role="status">
        <Typography variant="s1">
          {`Reading a sample of ${PREVIEW_SAMPLE} ${units.many}…`}
        </Typography>
        <LinearProgress aria-label="Reading a sample" />
      </Stack>
    );
  else if (!previewId)
    // The heading's Preview is the next step: a preview reads a sample.
    shown = (
      <Typography variant="s1" color="text.secondary">
        {stale
          ? `Your groups changed. Preview again to see them on a sample of ${PREVIEW_SAMPLE} ${units.many}.`
          : `Preview to see the groups on a sample of ${PREVIEW_SAMPLE} ${units.many} before you create it.`}
      </Typography>
    );
  else
    shown = (
      <Stack gap={1.5}>
        <Box sx={{ border: 1, borderColor: "divider", borderRadius: "8px" }}>
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            sx={{ px: 1.5, pt: 1.25, pb: 1 }}
          >
            <Typography variant="s1" sx={{ fontWeight: 500 }}>
              {`${title} · ${counted} ${counted === 1 ? "group" : "groups"}`}
            </Typography>
            <Box sx={{ flex: 1 }} />
            <Typography variant="s3" color="text.secondary">
              {`${formatCount(preview.data?.sampled ?? 0)} ${units.many}`}
            </Typography>
          </Stack>
          <Box sx={{ px: 1.5, pb: 1.5 }}>
            <CountBars
              items={found.map((g) => ({ label: g.name, value: g.sessions }))}
            />
          </Box>
        </Box>
        {examples && (
          <Stack
            component="ul"
            gap={1}
            sx={{
              m: 0,
              p: 1.5,
              listStyle: "none",
              border: 1,
              borderColor: "divider",
              borderRadius: "8px",
            }}
          >
            {examples.map((row) => (
              <Stack
                component="li"
                key={row.session_id}
                direction="row"
                alignItems="center"
                gap={1}
              >
                <Typography variant="s1" noWrap sx={{ flex: 1, minWidth: 0 }}>
                  “{row.excerpt}”
                </Typography>
                <Iconify icon="solar:arrow-right-linear" width={13} />
                <Chip size="small" label={row.label || "Other"} />
              </Stack>
            ))}
            {!examples.length && (
              <Typography variant="s1" color="text.secondary">
                No examples in the sample
              </Typography>
            )}
          </Stack>
        )}
        {examplesError && <Alert severity="warning">{examplesError}</Alert>}
      </Stack>
    );

  return (
    <CustomizeDrawer
      title="New grouping"
      subtitle="Each group becomes a topic."
      width={640}
      onClose={onClose}
      footer={
        <>
          {billed && Number.isFinite(startCredits) && (
            <Stack direction="row" alignItems="center" gap={0.5}>
              <Typography variant="s1" color="text.secondary">
                {`${estimateAsUsd(startCredits)} to start`}
              </Typography>
              <InfoTip
                title={`A new Group by option. Sorts the last 30 days, then every new ${units.one}.${Number.isFinite(per1k) ? ` About ${creditsAsUsd(per1k)} per 1,000 ${units.many}.` : ""}`}
              />
            </Stack>
          )}
          {pricing.data && !billed && (
            <Stack direction="row" alignItems="center" gap={0.5}>
              <Typography variant="s1" color="text.secondary">
                Not billed on this deployment
              </Typography>
              <InfoTip title="This deployment does not bill credits. Your model provider bills the reads." />
            </Stack>
          )}
          <Box sx={{ flex: 1 }} />
          <Button color="inherit" onClick={onClose}>
            Cancel
          </Button>
          {/* Why Create waits shows on hover and focus; a disabled button
              gets no pointer events, so its wrapper holds the tooltip. */}
          <Tooltip title={createTip} describeChild arrow>
            <Box component="span" sx={{ display: "inline-flex" }}>
              <Button
                variant="contained"
                color="primary"
                disabled={!ready || !previewed || create.isPending || noModel}
                onClick={submit}
              >
                {create.isPending ? "Creating…" : "Create grouping"}
              </Button>
            </Box>
          </Tooltip>
        </>
      }
    >
      <Stack gap={3}>
        <Box component="section" aria-label="Group by">
          <StepHeading
            n={1}
            title="Group by"
            help={`A grouping sorts every ${units.one} into groups, such as product area or language. You see a preview before anything is created.`}
          />
          <Box
            aria-busy={picksPending || undefined}
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "repeat(3,1fr)" },
              gap: 1,
            }}
          >
            {/* Where a pick comes from shows on hover and focus; the button
                keeps its name and is described by it. */}
            {picks.map((item) => (
              <Tooltip
                key={item.id}
                title={item.tip ?? item.question}
                describeChild
                arrow
              >
                <ButtonBase
                  aria-pressed={pick === item.id}
                  onClick={() => choose(item)}
                  sx={card(pick === item.id)}
                >
                  <Iconify
                    icon={item.icon ?? "solar:widget-4-linear"}
                    width={13}
                  />
                  <span>{item.name}</span>
                  {item.meta && (
                    <Typography
                      component="span"
                      variant="s3"
                      color="text.secondary"
                    >
                      {`· ${item.meta}`}
                    </Typography>
                  )}
                </ButtonBase>
              </Tooltip>
            ))}
            {picksPending &&
              [0, 1].map((i) => (
                <Skeleton
                  key={`pick-${i}`}
                  data-testid="pick-pending"
                  variant="rounded"
                  height={30}
                  sx={{ borderRadius: "8px" }}
                />
              ))}
          </Box>
          {own ? (
            <Stack gap={1.5} sx={{ mt: 1.5 }}>
              <TextField
                size="small"
                label="Your own grouping"
                placeholder="e.g. which product area it is about"
                value={question}
                autoFocus
                onChange={(event) => {
                  setQuestion(event.target.value);
                  // A pick's name goes with its question: your own is
                  // named after what you type, unless you name it.
                  if (pick) setName("");
                  setPick(null);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter") runPreview();
                }}
                helperText={`Topics reads ${units.many} and finds the groups. Press Enter to preview.`}
                inputProps={{ maxLength: 500 }}
              />
              <TextField
                size="small"
                label="Name"
                placeholder={groupingName(asked) || "e.g. Product area"}
                value={name}
                onChange={(event) => setName(event.target.value)}
                inputProps={{ maxLength: 80 }}
              />
            </Stack>
          ) : (
            <Button
              size="small"
              color="inherit"
              startIcon={<Iconify icon="solar:pen-linear" width={13} />}
              onClick={() => {
                setTouched(true);
                setOwn(true);
              }}
              sx={{ mt: 1 }}
            >
              Write your own
            </Button>
          )}
        </Box>
        <Box component="section" aria-label="Groups">
          <StepHeading n={2} title="Groups" />
          <Stack
            role="radiogroup"
            aria-label="How to find groups"
            direction={{ xs: "column", sm: "row" }}
            gap={1}
          >
            {modes(units.many).map(({ id, label, note }) => (
              <ButtonBase
                key={id}
                role="radio"
                aria-checked={mode === id}
                title={note}
                onClick={() => {
                  if (id === mode) return;
                  // Your list starts from the groups the last preview
                  // found (Other aside), as in the design.
                  if (id === "list" && !chips.length && found.length)
                    setChips(seedLabels(found));
                  if (previewId) setStale(true);
                  setMode(id);
                  setPreviewId(null);
                }}
                sx={{ ...card(mode === id), flex: 1 }}
              >
                <Radio
                  size="small"
                  checked={mode === id}
                  tabIndex={-1}
                  inputProps={{ "aria-hidden": true }}
                  sx={{ p: 0 }}
                />
                <span>{label}</span>
              </ButtonBase>
            ))}
          </Stack>
          {mode === "list" && (
            <Box sx={{ mt: 1.25 }}>
              <ChipBox
                chips={chips}
                many={capitalised(units.many)}
                onChange={(next) => {
                  setChips(next);
                  if (previewId) setStale(true);
                  setPreviewId(null);
                }}
              />
            </Box>
          )}
        </Box>
        <Box component="section" aria-label="Preview">
          <StepHeading
            n={3}
            title="Preview"
            help={`The groups it finds in a sample, then 5 real ${units.many} and the group each one got.`}
          >
            {previewId && preview.data?.status === "done" && (
              <Button
                size="small"
                color="inherit"
                disabled={sample.isPending}
                startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
                onClick={showExamples}
              >
                {examples ? "More examples" : "Show examples"}
              </Button>
            )}
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!ready || running}
              onClick={() => runPreview()}
            >
              Preview
            </Button>
          </StepHeading>
          {shown}
        </Box>
        {error && <Alert severity="error">{error}</Alert>}
      </Stack>
    </CustomizeDrawer>
  );
}

NewGroupingDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  // Called with the new grouping's id once it is created.
  onCreated: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
