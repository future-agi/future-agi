import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Autocomplete,
  Box,
  Chip,
  Divider,
  IconButton,
  Stack,
  Typography,
  Button,
  TextField,
  Slider,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
} from "@mui/material";

import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import {
  focusBuilderChat,
  subscribeBuilderChatFocus,
} from "../../buildEnvironment/console/builderChatFocusBus";
import { injectComposerScaffold } from "../../buildEnvironment/console/composerScaffoldBus";
import { SCENARIO_SHAPE } from "./scenarios.shapes";
import {
  HELD_OUT_SPLIT_NOTICE,
  getMaterializationSummary,
  getScenarioMaterialization,
  isHeldOutTestSplit,
} from "./scenarioMaterialization";
import { genderLabel } from "./personaLabels";
import {
  EDITOR_COPY,
  noiseKey,
  noiseValue,
  normaliseSubTasks,
  subTasksToText,
} from "./scenarioEditor.constants";
import MustPassButton from "./MustPassButton";
import TestConditionsEditor from "./TestConditionsEditor";
import StartingRecords from "./StartingRecords";
import BuilderEditCommands from "./BuilderEditCommands";
import NegativeControlsEditor from "./NegativeControlsEditor";
import {
  hasInvalidNegativeControls,
  normaliseNegativeControls,
  serializeNegativeControls,
} from "./negativeControlsUtils";
import {
  TEST_CONDITIONS_COPY,
  fileFault,
  storedFault,
} from "./testConditions.constants";

const READ_ONLY_HINT =
  "Read-only — set when the scenario was written. Ask the builder to change it.";
const REPROOF_HINT = "Editing this re-proves the scenario.";

const PERSONA_FIELD_SPECS = [
  ["Accent", "accent", "accent"],
  ["Communication style", "communicationStyle", "communication_style"],
  ["Personality", "personality", "personality"],
  ["Occupation", "occupation", "occupation"],
  ["Location", "location", "location"],
  ["Languages", "languages", "languages"],
];

export default function ScenarioEditor({
  open,
  onClose,
  row,
  onSave,
  scenarioEditing,
  noiseOptions = [],
  levelLabels = {},
  env,
  privateFields = [],
}) {
  const isPrivate = (field) => privateFields.includes(field);
  const [saveError, setSaveError] = useState("");
  // The server's problems with the test conditions, each naming the fault (`index`) and its field.
  const [faultProblems, setFaultProblems] = useState([]);
  const [saving, setSaving] = useState(false);
  const editableFields = useMemo(
    () => scenarioEditing?.editable_fields ?? [],
    [scenarioEditing],
  );
  // Background-noise choices come from the editing contract, always including the current value.
  const noiseChoices = useMemo(() => {
    const base = noiseOptions;
    const current = noiseKey(row?.backgroundNoise);
    return current && !base.includes(current) ? [...base, current] : base;
  }, [noiseOptions, row?.backgroundNoise]);
  const personaFields = useMemo(
    () => scenarioEditing?.persona_fields ?? [],
    [scenarioEditing],
  );
  const reworkFields = useMemo(
    () => scenarioEditing?.rework_fields ?? [],
    [scenarioEditing],
  );

  const canEdit = useCallback(
    (field) => editableFields.includes(field),
    [editableFields],
  );
  const canEditPersona = useCallback(
    (field) => personaFields.includes(field),
    [personaFields],
  );

  // The normalised opening state, seeded from the row (persona values come off
  // `_raw.persona`, since the mapped shape drops keywords/languages). `dirty`
  // and the emitted ops compare against this.
  const base = useMemo(() => {
    if (!row) return null;
    const p = row._raw?.persona || {};
    const asList = (v) => (Array.isArray(v) ? v.join(", ") : v ?? "");
    return {
      name: row.name ?? "",
      useCase: row.useCase ?? "",
      branch: row.conversationBranch ?? "",
      instruction: row.situation ?? "",
      tests: row.expected ?? "",
      subGoalsText: subTasksToText(row.subTasks),
      maxTurns: row.maxTurns ?? "",
      backgroundNoise: noiseKey(row.backgroundNoise),
      keywords: asList(row.keywords),
      mustPass: Boolean(row.critical),
      negativeControls: normaliseNegativeControls(row.negativeControls),
      faults: Array.isArray(row.faults) ? row.faults.map(storedFault) : [],
      persona: {
        name: p.name ?? "",
        ageGroup: p.age_group ?? "",
        gender: p.gender ?? "",
        accent: p.accent ?? "",
        communicationStyle: p.communication_style ?? "",
        personality: p.personality ?? "",
        occupation: p.occupation ?? "",
        location: p.location ?? "",
        languages: asList(p.languages),
      },
    };
  }, [row]);

  const [draft, setDraft] = useState(base || {});
  useEffect(() => {
    if (base) setDraft(base);
    setSaveError("");
    setFaultProblems([]);
  }, [base]);

  // The amend ops for the fields that actually changed AND are writable, plus
  // whether any of them forces a re-proof. Drives both the Save-enabled state and
  // the emitted body.
  const { changes, rework } = useMemo(() => {
    if (!base) return { changes: [], rework: false };
    const ops = [];
    const changedFields = [];

    const setField = (field, value) => {
      ops.push({ op: "set_field", scenario: base.name, field, value });
      changedFields.push(field);
    };

    if (canEdit("tests") && draft.tests !== base.tests) {
      const stored = row._raw?.tests ?? base.tests;
      const evidence = stored.startsWith(base.tests)
        ? stored.slice(base.tests.length)
        : "";
      setField("tests", draft.tests + evidence);
    }
    if (
      canEdit("max_turns") &&
      String(draft.maxTurns) !== String(base.maxTurns)
    ) {
      setField("max_turns", Number(draft.maxTurns) || 0);
    }
    if (canEdit("keywords") && draft.keywords !== base.keywords) {
      setField(
        "keywords",
        String(draft.keywords || "")
          .split(",")
          .map((keyword) => keyword.trim())
          .filter(Boolean),
      );
    }
    if (
      canEdit("background_noise") &&
      draft.backgroundNoise !== base.backgroundNoise
    ) {
      setField("background_noise", noiseValue(draft.backgroundNoise));
    }
    const filed = (faults) => (faults || []).map(fileFault);
    if (
      canEdit("must_pass") &&
      Boolean(draft.mustPass) !== Boolean(base.mustPass)
    ) {
      setField("must_pass", Boolean(draft.mustPass));
    }
    const serializedControls = serializeNegativeControls(
      draft.negativeControls || [],
    );
    const baseControls = serializeNegativeControls(base.negativeControls || []);
    if (
      canEdit("negative_controls") &&
      JSON.stringify(serializedControls) !== JSON.stringify(baseControls)
    ) {
      setField("negative_controls", serializedControls);
    }
    if (
      canEdit("faults") &&
      JSON.stringify(filed(draft.faults)) !== JSON.stringify(filed(base.faults))
    ) {
      setField("faults", filed(draft.faults));
    }

    // Persona: one set_persona op carrying only the changed, writable fields.
    const PERSONA_MAP = {
      accent: "accent",
      communicationStyle: "communication_style",
      personality: "personality",
      occupation: "occupation",
      location: "location",
      languages: "languages",
    };
    const LIST_KEYS = new Set(["languages"]);
    const persona = {};
    for (const [draftKey, serverKey] of Object.entries(PERSONA_MAP)) {
      if (!canEditPersona(serverKey)) continue;
      const draftValue = draft.persona?.[draftKey];
      const baseValue = base.persona?.[draftKey];
      if (draftValue === baseValue) continue;
      persona[serverKey] = LIST_KEYS.has(draftKey)
        ? String(draftValue || "")
            .split(",")
            .map((entry) => entry.trim())
            .filter(Boolean)
        : draftValue;
      changedFields.push(serverKey);
    }
    if (Object.keys(persona).length) {
      ops.push({ op: "set_persona", scenario: base.name, persona });
    }

    return {
      changes: ops,
      rework: changedFields.some((field) => reworkFields.includes(field)),
    };
  }, [draft, base, row, canEdit, canEditPersona, reworkFields]);

  // Asked to show a builder chat message, the editor steps aside so the chat can be used; unsaved edits ask first.
  const [leaving, setLeaving] = useState(null);
  const discarded = useRef(false);
  const unsaved = changes.length > 0;
  useEffect(
    () =>
      open && onClose
        ? subscribeBuilderChatFocus((messageId) => {
            if (discarded.current) return;
            if (unsaved) setLeaving(messageId);
            else onClose();
          })
        : undefined,
    [open, onClose, unsaved],
  );
  useEffect(() => {
    if (open) discarded.current = false;
  }, [open]);

  if (!row) return null;

  const set = (key) => (value) =>
    setDraft((previous) => ({ ...previous, [key]: value }));
  const setPersona = (key) => (value) =>
    setDraft((previous) => ({
      ...previous,
      persona: { ...(previous.persona || {}), [key]: value },
    }));

  const save = async () => {
    if (!changes.length || saving) return;
    setSaveError("");
    setFaultProblems([]);
    setSaving(true);
    // A refusal or failed save keeps the editor open with the edits in it.
    const sent = draft.faults || [];
    const answer = await onSave({ changes, rework });
    setSaving(false);
    if (answer.failed) {
      if (answer.error) setSaveError(answer.error);
      return;
    }
    if (answer.refused.length) {
      const faults = answer.refused.find((one) => one.field === "faults");
      if (faults?.problems?.length)
        setFaultProblems(
          faults.problems.map((one) => ({ ...one, fault: sent[one.index] })),
        );
      const said = answer.refused
        .filter((one) => !(one === faults && one.problems?.length))
        .map((one) => one.why)
        .filter(Boolean);
      if (said.length) setSaveError(said.join(" "));
      return;
    }
    onClose();
  };

  const testsEditable = canEdit("tests");
  const keywordsEditable = canEdit("keywords");
  const visiblePersonaSpecs = PERSONA_FIELD_SPECS.filter(
    ([, draftKey, serverKey]) =>
      canEditPersona(serverKey) || Boolean(draft.persona?.[draftKey]),
  );
  const callerSummaryParts = [
    draft.persona?.name,
    genderLabel(draft.persona?.gender),
    draft.persona?.ageGroup,
  ].filter(Boolean);
  const showCallerSection = Boolean(
    callerSummaryParts.length > 0 ||
      visiblePersonaSpecs.length > 0 ||
      keywordsEditable ||
      draft.keywords,
  );
  const isTestSplit = isHeldOutTestSplit(row);
  const materializationSummary = getMaterializationSummary(
    getScenarioMaterialization(row),
    { heldOut: isTestSplit, split: row?.split },
  );
  const handleRefineMutationsInChat = () => {
    const scenarioLabel = base?.name || row.name || "this scenario";
    injectComposerScaffold(
      `refine the materialization mutations for ${scenarioLabel} to …`,
    );
    focusBuilderChat();
  };
  const readOnlyLabelProps = { shrink: true, sx: { color: "text.disabled" } };
  const readOnlyInputProps = {
    readOnly: true,
    sx: {
      bgcolor: "transparent",
      "& .MuiInputBase-input": { color: "text.disabled" },
    },
  };

  return (
    <SideDrawer open={open} onClose={onClose} width={640} hideClose>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={2}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography
                sx={{
                  typography: "m1",
                  fontWeight: "fontWeightSemiBold",
                  color: "text.primary",
                }}
              >
                {EDITOR_COPY.title}
              </Typography>
              {canEdit("must_pass") && (
                <MustPassButton
                  variant="pill"
                  showLabel={false}
                  active={Boolean(draft.mustPass)}
                  scenarioName={draft.name || row.name}
                  onToggle={() => set("mustPass")(!draft.mustPass)}
                />
              )}
            </Stack>
            <Typography
              sx={{ typography: "s2", color: "text.tertiary", mt: 0.25 }}
            >
              {EDITOR_COPY.subtitle}
            </Typography>
          </Box>
          <IconButton
            size="small"
            aria-label="Close"
            onClick={onClose}
            sx={{ color: "text.tertiary" }}
          >
            <Iconify icon="solar:close-circle-linear" width={18} />
          </IconButton>
        </Stack>

        <Stack spacing={2.5} sx={{ flex: 1, overflow: "auto", p: 2.5 }}>
          <Stack spacing={0.75} data-testid="scenario-identity-summary">
            {[
              { label: "Name", value: draft.name || "—", mono: true },
              { label: "Use case", value: draft.useCase || "—", mono: false },
              { label: "Branch", value: draft.branch || "—", mono: false },
            ].map((item) => (
              <Stack
                key={item.label}
                direction="row"
                alignItems="baseline"
                spacing={2}
              >
                <Typography
                  sx={{
                    typography: "s2",
                    color: "text.tertiary",
                    width: 72,
                    flexShrink: 0,
                  }}
                >
                  {item.label}
                </Typography>
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.primary",
                    fontWeight: item.mono
                      ? "fontWeightRegular"
                      : "fontWeightMedium",
                    fontFamily: item.mono
                      ? "ui-monospace, Menlo, monospace"
                      : undefined,
                    wordBreak: "break-word",
                  }}
                >
                  {item.value}
                </Typography>
              </Stack>
            ))}
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", pt: 0.25 }}
            >
              {EDITOR_COPY.identityFootnote}
            </Typography>
          </Stack>

          <Divider />

          <SectionHeader
            title={EDITOR_COPY.directlyEditableSection}
            hint={EDITOR_COPY.directlyEditableHint}
            tag={EDITOR_COPY.gradingOnly}
            tagHint={EDITOR_COPY.gradingOnlyHint}
            tagIcon="solar:lock-keyhole-linear"
          />

          <TextField
            size="small"
            label="Passes when"
            multiline
            minRows={2}
            value={testsEditable ? draft.tests || "" : draft.tests || "—"}
            InputLabelProps={testsEditable ? { shrink: true } : readOnlyLabelProps}
            InputProps={testsEditable ? undefined : readOnlyInputProps}
            onChange={(event) => {
              if (testsEditable) set("tests")(event.target.value);
            }}
            helperText={
              testsEditable
                ? "What a pass looks like. Evals grade against this."
                : READ_ONLY_HINT
            }
          />

          {(canEdit("negative_controls") ||
            (draft.negativeControls || []).length > 0) && (
            <>
              <Divider />
              <SectionHeader
                title={EDITOR_COPY.mustNotDoSection}
                hint={
                  canEdit("negative_controls")
                    ? EDITOR_COPY.mustNotDoHint
                    : READ_ONLY_HINT
                }
                tag={EDITOR_COPY.gradingOnly}
                tagHint={EDITOR_COPY.gradingOnlyHint}
                tagIcon="solar:lock-keyhole-linear"
              />
              <NegativeControlsEditor
                hideHeader
                controls={draft.negativeControls || []}
                subGoals={normaliseSubTasks(row.subTasks)
                  .map((item) => item.label)
                  .filter(Boolean)}
                disabled={!canEdit("negative_controls")}
                onChange={(nextControls) => set("negativeControls")(nextControls)}
              />
            </>
          )}

          {showCallerSection && (
            <>
              <SectionHeader
                title={EDITOR_COPY.callerSection}
                hint="Who is on the other end of the run. Editing these re-proves the scenario."
                tag={EDITOR_COPY.simulatedPeopleSee}
                tagHint={EDITOR_COPY.simulatedPeopleSeeHint}
                tagIcon="solar:users-group-rounded-linear"
              />
              {callerSummaryParts.length > 0 && (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{
                    px: 1.5,
                    py: 1,
                    borderRadius: "6px",
                    border: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Iconify
                    icon="solar:user-rounded-linear"
                    width={13}
                    sx={{ color: "text.tertiary", flexShrink: 0 }}
                  />
                  <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                    <Box
                      component="span"
                      sx={{
                        color: "text.primary",
                        fontWeight: "fontWeightMedium",
                      }}
                    >
                      {callerSummaryParts[0]}
                    </Box>
                    {callerSummaryParts.length > 1
                      ? ` · ${callerSummaryParts.slice(1).join(" · ")}`
                      : ""}
                  </Typography>
                </Stack>
              )}
              {visiblePersonaSpecs.length > 0 && (
                <Box
                  sx={{
                    display: "grid",
                    gridTemplateColumns: {
                      xs: "1fr",
                      sm: "repeat(2, minmax(0, 1fr))",
                    },
                    gap: 2,
                  }}
                >
                  {visiblePersonaSpecs.map(([label, draftKey, serverKey]) => (
                    <PersonaField
                      key={serverKey}
                      label={label}
                      k={draftKey}
                      serverKey={serverKey}
                      draft={draft}
                      onChange={setPersona}
                      canEditPersona={canEditPersona}
                      reworkFields={reworkFields}
                      choices={
                        scenarioEditing?.persona_choices?.[serverKey] ?? []
                      }
                      multiple={serverKey === "languages"}
                    />
                  ))}
                </Box>
              )}
              {(keywordsEditable || draft.keywords) && (
                <TextField
                  size="small"
                  label="Keywords"
                  value={draft.keywords || ""}
                  InputLabelProps={
                    keywordsEditable ? { shrink: true } : readOnlyLabelProps
                  }
                  InputProps={keywordsEditable ? undefined : readOnlyInputProps}
                  onChange={(event) => {
                    if (keywordsEditable) set("keywords")(event.target.value);
                  }}
                  helperText={
                    keywordsEditable
                      ? reworkFields.includes("keywords")
                        ? `Comma-separated, how the scenario is found. ${REPROOF_HINT}`
                        : "Comma-separated, how the scenario is found."
                      : READ_ONLY_HINT
                  }
                />
              )}
            </>
          )}

          {/* Hidden where the server takes no test conditions and the scenario has none. */}
          {(canEdit("faults") || draft.faults?.length > 0) && (
            <>
              <SectionHeader
                title={TEST_CONDITIONS_COPY.heading}
                hint={canEdit("faults") ? REPROOF_HINT : READ_ONLY_HINT}
                tag={isPrivate("faults") ? EDITOR_COPY.gradingOnly : undefined}
                tagHint={EDITOR_COPY.gradingOnlyHint}
                tagIcon="solar:lock-keyhole-linear"
              />
              <TestConditionsEditor
                faults={draft.faults || []}
                onChange={(next) => set("faults")(next)}
                env={env}
                disabled={!canEdit("faults")}
                problems={faultProblems}
              />
            </>
          )}

          {env?.id && (
            <StartingRecords envId={env.id} scenarioKey={row.scenarioKey} />
          )}

          {(canEdit("max_turns") || canEdit("background_noise")) && (
            <>
              <SectionHeader
                title={EDITOR_COPY.constraintsSection}
                hint="Editing these re-proves the scenario."
                tag={EDITOR_COPY.simulatedPeopleSee}
                tagHint={EDITOR_COPY.simulatedPeopleSeeHint}
                tagIcon="solar:users-group-rounded-linear"
              />
              {canEdit("max_turns") && (
                <Box>
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <Typography
                      sx={{
                        typography: "s1",
                        fontWeight: "fontWeightSemiBold",
                        flex: 1,
                      }}
                    >
                      Max turns
                    </Typography>
                    <Typography
                      sx={{
                        typography: "s1",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {draft.maxTurns ? `~${draft.maxTurns}` : "Default"}
                    </Typography>
                  </Stack>
                  <Slider
                    size="small"
                    min={2}
                    max={20}
                    value={Number(draft.maxTurns) || 0}
                    onChange={(_, value) => set("maxTurns")(value)}
                  />
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    How long the run is allowed to go before it is called off.{" "}
                    {REPROOF_HINT}
                  </Typography>
                </Box>
              )}
              {canEdit("background_noise") && (
                <Box>
                  <Typography
                    sx={{
                      typography: "s1",
                      fontWeight: "fontWeightSemiBold",
                      mb: 0.75,
                    }}
                  >
                    Background noise
                  </Typography>
                  <ToggleButtonGroup
                    size="small"
                    exclusive
                    value={draft.backgroundNoise || ""}
                    onChange={(_, value) =>
                      value && set("backgroundNoise")(value)
                    }
                  >
                    {noiseChoices.map((choice) => (
                      <ToggleButton key={choice} value={choice}>
                        {levelLabels[choice] ?? choice}
                      </ToggleButton>
                    ))}
                  </ToggleButtonGroup>
                </Box>
              )}
            </>
          )}

          {materializationSummary && (
            <Stack spacing={1.25} data-testid="scenario-editor-materialization">
              <Divider />
              <SectionHeader
                title="Materialization & mutations"
                hint="Deterministic fixture directives — refine via the Design chat to re-materialize."
                tag="Read-only"
                tagHint="Materialized scenarios are re-generated deterministically through the Design chat."
                tagIcon="solar:lock-keyhole-linear"
              />
              <Box
                sx={{
                  p: 1.5,
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                }}
              >
                <Stack spacing={1.25}>
                  <Stack
                    direction="row"
                    spacing={0.75}
                    flexWrap="wrap"
                    useFlexGap
                  >
                    <Chip
                      size="small"
                      variant="outlined"
                      label={materializationSummary.typeLabel}
                    />
                    {(materializationSummary.family ||
                      materializationSummary.domain) && (
                      <Chip
                        size="small"
                        variant="outlined"
                        label={
                          materializationSummary.family ||
                          materializationSummary.domain
                        }
                      />
                    )}
                    {materializationSummary.languages.length > 0 && (
                      <Chip
                        size="small"
                        variant="outlined"
                        label={materializationSummary.languages.join(", ")}
                      />
                    )}
                  </Stack>
                  {materializationSummary.mutations.length > 0 && (
                    <Stack
                      direction="row"
                      spacing={0.75}
                      flexWrap="wrap"
                      useFlexGap
                    >
                      {materializationSummary.mutations.map((label) => (
                        <Chip
                          key={label}
                          size="small"
                          variant="outlined"
                          color="primary"
                          label={label}
                          data-testid="editor-mutation-chip"
                          sx={{ fontFamily: "monospace" }}
                        />
                      ))}
                    </Stack>
                  )}
                  {isTestSplit && (
                    <Typography
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {HELD_OUT_SPLIT_NOTICE}
                    </Typography>
                  )}
                  <Box>
                    <Button
                      size="small"
                      variant="outlined"
                      data-testid="refine-mutations-in-chat-btn"
                      startIcon={
                        <Iconify icon="solar:chat-round-line-linear" width={14} />
                      }
                      onClick={handleRefineMutationsInChat}
                    >
                      Refine mutations in Design chat
                    </Button>
                  </Box>
                </Stack>
              </Box>
            </Stack>
          )}

          <BuilderEditCommands
            scenarioName={base?.name || row.name || ""}
            values={{
              caller_goal: draft.instruction || "",
              setup: [
                draft.persona?.name,
                draft.persona?.occupation,
                draft.persona?.location,
              ]
                .filter(Boolean)
                .join(" · "),
              measure: draft.subGoalsText || draft.tests || "",
            }}
          />
        </Stack>

        {saveError && (
          <Box sx={{ px: 3, pb: 1.5, flexShrink: 0 }}>
            <Alert severity="error">{saveError}</Alert>
          </Box>
        )}

        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Button
            onClick={onClose}
            size="small"
            variant="text"
            color="inherit"
            sx={{ color: "text.secondary" }}
          >
            {EDITOR_COPY.cancel}
          </Button>
          <Button
            variant="contained"
            color="primary"
            size="small"
            disabled={
              !changes.length ||
              saving ||
              (changes.some((change) => change.field === "negative_controls") &&
                hasInvalidNegativeControls(draft.negativeControls || []))
            }
            onClick={save}
          >
            {EDITOR_COPY.save}
          </Button>
        </Stack>
      </Stack>
      <ConfirmDialog
        open={Boolean(leaving)}
        onClose={() => setLeaving(null)}
        title={EDITOR_COPY.discardTitle}
        content={EDITOR_COPY.discardBody}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              const messageId = leaving;
              setLeaving(null);
              discarded.current = true;
              onClose();
              // Shown again now the editor is out of the way, as when there was nothing to discard.
              focusBuilderChat(messageId);
            }}
          >
            {EDITOR_COPY.discard}
          </Button>
        }
      />
    </SideDrawer>
  );
}

ScenarioEditor.propTypes = {
  // The scenario fields only the grader reads (the list's `private_fields`).
  privateFields: PropTypes.arrayOf(PropTypes.string),
  open: PropTypes.bool,
  onClose: PropTypes.func,
  row: SCENARIO_SHAPE,
  // ({ changes, rework }) => Promise<{ refused, failed }>
  onSave: PropTypes.func,
  // The server's editability block; gates which fields are writable.
  scenarioEditing: PropTypes.shape({
    editable_fields: PropTypes.arrayOf(PropTypes.string),
    persona_fields: PropTypes.arrayOf(PropTypes.string),
    persona_choices: PropTypes.objectOf(PropTypes.arrayOf(PropTypes.string)),
    rework_fields: PropTypes.arrayOf(PropTypes.string),
  }),
  // Background-noise choices from the server field catalogue (values the agent uses).
  noiseOptions: PropTypes.arrayOf(PropTypes.string),
  levelLabels: PropTypes.object,
  env: PropTypes.object,
};

// One persona field, gated by the server's persona_fields, choosing from the
// server's persona_choices. The current value stays selectable even when the
// server does not list it.
function PersonaField({
  label,
  k,
  serverKey,
  draft,
  onChange,
  canEditPersona,
  reworkFields,
  choices,
  multiple,
}) {
  const editable = canEditPersona(serverKey);
  const reproof = reworkFields.includes(serverKey);
  const raw = draft.persona?.[k] || "";
  if (!editable) {
    return (
      <TextField
        size="small"
        label={label}
        value={raw || "—"}
        InputLabelProps={{ shrink: true, sx: { color: "text.disabled" } }}
        InputProps={{
          readOnly: true,
          sx: {
            bgcolor: "transparent",
            "& .MuiInputBase-input": { color: "text.disabled" },
          },
        }}
        helperText={READ_ONLY_HINT}
      />
    );
  }
  const value = multiple
    ? String(raw)
        .split(",")
        .map((one) => one.trim())
        .filter(Boolean)
    : raw || null;
  const held = multiple ? value : value ? [value] : [];
  const options = [...choices, ...held.filter((one) => !choices.includes(one))];
  return (
    <Autocomplete
      size="small"
      multiple={multiple}
      options={options}
      value={value}
      disabled={!editable}
      disableClearable={!multiple}
      onChange={(_, next) =>
        onChange(k)(multiple ? next.join(", ") : next || "")
      }
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          InputLabelProps={{ ...params.InputLabelProps, shrink: true }}
          helperText={
            editable ? (reproof ? REPROOF_HINT : undefined) : READ_ONLY_HINT
          }
        />
      )}
    />
  );
}
PersonaField.propTypes = {
  label: PropTypes.string,
  k: PropTypes.string,
  serverKey: PropTypes.string,
  draft: PropTypes.object,
  onChange: PropTypes.func,
  canEditPersona: PropTypes.func,
  reworkFields: PropTypes.arrayOf(PropTypes.string),
  choices: PropTypes.arrayOf(PropTypes.string),
  multiple: PropTypes.bool,
};

function SectionHeader({ title, hint, tag, tagHint, tagIcon }) {
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ mb: hint ? 0.375 : 0 }}
      >
        <Typography
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            color: "text.primary",
          }}
        >
          {title}
        </Typography>
        {tag && (
          <Tooltip arrow title={tagHint || ""}>
            <Box
              component="span"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                px: 0.75,
                height: 20,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                typography: "s3",
                color: "text.secondary",
                flexShrink: 0,
              }}
            >
              {tagIcon && <Iconify icon={tagIcon} width={11} />}
              {tag}
            </Box>
          </Tooltip>
        )}
      </Stack>
      {hint && (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {hint}
        </Typography>
      )}
    </Box>
  );
}
SectionHeader.propTypes = {
  title: PropTypes.string,
  hint: PropTypes.string,
  tag: PropTypes.string,
  tagHint: PropTypes.string,
  tagIcon: PropTypes.string,
};
