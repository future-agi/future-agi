import { isSurfaceShown } from "src/launch/launchSwitch";
import { Box, Button, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useFieldArray, useWatch } from "react-hook-form";
import { usePromptVersions } from "src/api/develop/prompt";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import CustomModelDropdownControl from "src/components/custom-model-dropdown/CustomModelDropdownControl";
import { VERSION_STATUS } from "src/sections/agent-playground/utils/constants";
import NewModelRenderWithParamsTool from "./NewModelRenderWithParamsTool";
import VersionMenuSelect from "./VersionMenuSelect";
import { PROMPT_CONFIG_TYPE } from "../constants";
import { useGetAgentVersions } from "../../../../api/experiment/use-get-agents.js";
import RunLetterBadge from "../RunLetterBadge";
import RunCardShell from "../RunCardShell";
import { getRandomId } from "src/utils/utils";
import { escapeModelKey } from "../utils";
import {
  promptVersionConfiguration,
  promptVersionModel,
} from "../promptVersionConfiguration";
import { useExperimentForm } from "../ExperimentFormContext";
import { toneSx } from "../toneSx";
import {
  mappingChipLabel,
  mappingStatus,
  variablesInMessages,
} from "../variableMapping";
import { requestMappingFocus } from "../mappingFocus";
import ToolModesBlock from "../ToolModesBlock";
import RowLimits from "src/sections/common/RunSettings/RowLimits";
import { editSettingLocked } from "../editRunSettings";
import TryOnOneRow from "../TryOnOneRow";
import { cardRunConfig, unmappedBlockText } from "../tryOnOneRowModel";
import { EXPERIMENT_STEP } from "../constants";
import { INPUT_SYNONYMS } from "src/sections/common/RunSources/runOnRows";
import { useRunExperimentStore } from "../../states";
import { PLAYGROUND_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";

const sameList = (a = [], b = []) =>
  a.length === b.length && a.every((x, i) => x === b[i]);

// A copied inline prompt's message text (a string, or text parts).
const copiedMessageText = (message) =>
  Array.isArray(message?.content)
    ? message.content
        .filter((part) => part?.type === "text")
        .map((part) => part.text)
        .join(" ")
    : String(message?.content ?? "");

/**
 * A Prompt or Agent run card (PRODUCT-SPEC §3.8 step 1). Prompt: version
 * (drafts disabled) and one row per model, each row one run. Agent: graph
 * and version, prefilled from the graph's active version. Variables are
 * listed here and mapped on the Data step.
 */
const AgentPromptRenderer = ({
  prompt,
  onRemove,
  setValue,
  control,
  index,
  getValues,
  watch,
  unregister,
  fieldPrefix = "config",
  type = "prompt",
  letters = [],
  showErrors = false,
  readOnlyTarget = false,
}) => {
  const {
    nextOrdinal,
    mappingColumns,
    datasetId,
    exampleCount,
    isEditing,
    setVersionPrefillPending,
  } = useExperimentForm();
  // On Edit, the limits change only where the edit contract saves them and
  // the form holds the ones the experiment stores.
  const settingsBase = useWatch({ control, name: "runSettingsBase" });
  const limitsLocked = editSettingLocked("limits", {
    isEditing,
    base: settingsBase,
  });
  const [open, setOpen] = useState(false);
  const isPrompt = type === PROMPT_CONFIG_TYPE.PROMPT;
  const copied = isPrompt && Boolean(prompt?.copyOf);
  const promptVersions = usePromptVersions(isPrompt ? prompt?.promptId : null);
  const agentVersions = useGetAgentVersions(
    isPrompt ? null : prompt?.agentId,
    null,
  );

  const versions = useMemo(() => {
    if (isPrompt)
      return promptVersions.data?.pages?.flatMap((p) => p?.results ?? []) ?? [];
    return (
      agentVersions.data?.pages?.flatMap((p) => p?.result?.versions ?? []) ?? []
    );
  }, [isPrompt, promptVersions.data, agentVersions.data]);

  const versionField = isPrompt ? "promptVersion" : "agentVersion";
  const selectedVersionId = useWatch({
    control,
    name: `${fieldPrefix}.${versionField}`,
  });
  const isDraftVersion = (v) =>
    isPrompt ? Boolean(v?.is_draft) : v?.status === VERSION_STATUS.DRAFT;
  const labelOf = (v) =>
    isPrompt ? v?.template_version ?? "" : `v${v?.version_number}`;
  const selected = versions.find((v) => v?.id === selectedVersionId);
  const versionConfiguration = useMemo(
    () => promptVersionConfiguration(selected?.prompt_config_snapshot),
    [selected],
  );
  const versionModel = useMemo(
    () => promptVersionModel(selected?.prompt_config_snapshot),
    [selected],
  );
  // v2.1 g4 (card:prompt): a deep link's version that this prompt or agent
  // does not have is said, not silently swapped for the default.
  const wantedVersion = prompt?.wantedVersion;
  const wantedAbsent =
    wantedVersion != null &&
    versions.length > 0 &&
    !versions.some(
      (v) =>
        v?.id === wantedVersion ||
        String(labelOf(v)).replace(/^v/i, "") ===
          String(wantedVersion).replace(/^v/i, ""),
    );
  // The versions come in pages. Read on until the card's version, or the one
  // a link names, is in the list. A page that failed ends the search.
  const {
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  } = isPrompt ? promptVersions : agentVersions;
  const seekingVersion = Boolean(
    hasNextPage &&
      !isFetchNextPageError &&
      (selectedVersionId ? !selected : wantedAbsent),
  );
  useEffect(() => {
    if (seekingVersion && !isFetchingNextPage) fetchNextPage?.();
  }, [seekingVersion, isFetchingNextPage, fetchNextPage, versions]);
  const wantedMissing =
    wantedAbsent &&
    !seekingVersion &&
    (!hasNextPage || Boolean(isFetchNextPageError));

  // Default: the prompt's default version, else the newest saved one. Never
  // a draft (it cannot run). A version the card already has is never
  // replaced, also when the list does not hold it.
  useEffect(() => {
    if (!versions.length || readOnlyTarget) return;
    if (selectedVersionId || seekingVersion) return;
    const saved = versions.filter((v) => !isDraftVersion(v));
    // R4 P5: a deep link's `prompt_version=1` picks V1.
    const wanted = prompt?.wantedVersion;
    const wantedPick =
      wanted != null
        ? saved.find(
            (v) =>
              String(v?.template_version ?? "").replace(/^v/i, "") ===
                String(wanted).replace(/^v/i, "") || v?.id === wanted,
          )
        : null;
    const pick =
      wantedPick ||
      (isPrompt && saved.find((v) => v?.is_default)) ||
      saved[0] ||
      null;
    if (pick) setValue(`${fieldPrefix}.${versionField}`, pick.id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [versions, selectedVersionId, seekingVersion]);

  // Mirror what the steps need before releasing Continue: the version label,
  // draft flag and variables (mapped on Data), not just the completed query.
  const [mirroredVersion, setMirroredVersion] = useState(null);
  useEffect(() => {
    if (!selected) return;
    // IT-R4 G1 P1: the `{{…}}` names the prompt's messages use, so a
    // prompt edited in this session maps what it uses (with the saved
    // variable_names).
    const saved = selected.variable_names ?? {};
    const variables = isPrompt
      ? [
          ...new Set([
            ...(Array.isArray(saved) ? saved : Object.keys(saved)),
            ...variablesInMessages(
              selected.prompt_config_snapshot?.messages ?? [],
            ),
          ]),
        ]
      : // An agent's global variables are filled from the row's columns of
        // the same name by the runner, not by the Data step's mapping; the
        // card shows them and their status below (agentVariables).
        [];
    const current = getValues(fieldPrefix) ?? {};
    if (current.versionLabel !== labelOf(selected))
      setValue(`${fieldPrefix}.versionLabel`, labelOf(selected));
    if (Boolean(current.isDraft) !== isDraftVersion(selected))
      setValue(`${fieldPrefix}.isDraft`, isDraftVersion(selected));
    if (!sameList(current.variables ?? [], variables))
      setValue(`${fieldPrefix}.variables`, variables);
    // W1-5: the version's messages, so the Data step can show the prompt
    // this run sends on the sample row (not sent: the schema drops it).
    const messages = isPrompt
      ? selected.prompt_config_snapshot?.messages ?? []
      : [];
    if (
      JSON.stringify(current.templateMessages ?? []) !==
      JSON.stringify(messages)
    )
      setValue(`${fieldPrefix}.templateMessages`, messages);
    setMirroredVersion(selected);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected]);

  // Only automatic prompt-version resolution is pending, not invalid input.
  // Empty/error/draft-only results finish; ordinary validation still owns them.
  const prefillPending = Boolean(
    isPrompt &&
      prompt?.promptId &&
      !copied &&
      !readOnlyTarget &&
      (promptVersions.isPending ||
        promptVersions.isLoading ||
        seekingVersion ||
        (!selectedVersionId && versions.some((v) => !isDraftVersion(v))) ||
        (selected && mirroredVersion !== selected)),
  );
  useLayoutEffect(() => {
    // UI context only: no dirty field or transient value in a create payload.
    setVersionPrefillPending?.(fieldPrefix, prefillPending);
    return () => setVersionPrefillPending?.(fieldPrefix, false);
  }, [fieldPrefix, prefillPending, setVersionPrefillPending]);

  const { fields, remove, replace } = useFieldArray({
    control,
    name: `${fieldPrefix}.model`,
  });
  const watchModels = useWatch({ control, name: `${fieldPrefix}.model` });
  // Track the saved version id this card started with (Edit / Duplicate /
  // Start from) so mount hydration preserves its persisted model, while
  // switching to any other version (including when the starting version
  // could not be loaded) loads the newly picked version's model.
  const initialSavedVersionIdRef = useRef(selectedVersionId || null);
  const lastModelVersionIdRef = useRef(null);
  const currentValidModels = fields.filter((m) => m?.value);
  const pendingModelSwitch = Boolean(
    isPrompt &&
      !copied &&
      !readOnlyTarget &&
      selected &&
      versionModel &&
      lastModelVersionIdRef.current !== selected.id &&
      !(
        lastModelVersionIdRef.current === null &&
        initialSavedVersionIdRef.current &&
        selected.id === initialSavedVersionIdRef.current
      ) &&
      currentValidModels.length <= 1 &&
      currentValidModels[0]?.value !== versionModel.value,
  );
  useEffect(() => {
    if (!isPrompt || copied || readOnlyTarget || !selected) return;
    const versionId = selected.id;
    if (lastModelVersionIdRef.current === versionId) return;
    const isInitialSync = lastModelVersionIdRef.current === null;
    lastModelVersionIdRef.current = versionId;
    if (
      isInitialSync &&
      initialSavedVersionIdRef.current &&
      versionId === initialSavedVersionIdRef.current
    ) {
      return;
    }
    if (!versionModel) return;
    const currentModels = (getValues(`${fieldPrefix}.model`) ?? []).filter(
      (m) => m?.value,
    );
    // Do not wipe a multi-model comparison card when changing versions.
    if (currentModels.length > 1) return;
    const prev = currentModels[0];
    if (prev?.value === versionModel.value) return;
    const existingParams = getValues?.(`${fieldPrefix}.modelParams`);
    if (existingParams && typeof existingParams === "object") {
      // Clear every stale modelParams entry on this single-model card (not
      // just prev.value) so an orphaned entry from an earlier manual model
      // override cannot be inherited via sibling firstRowParams over the new
      // version's fallbackParams.
      Object.keys(existingParams).forEach((key) => {
        unregister?.(`${fieldPrefix}.modelParams.${key}`);
      });
      if (Object.keys(existingParams).length) {
        setValue(`${fieldPrefix}.modelParams`, {}, { shouldDirty: true });
      }
    } else if (prev?.value) {
      unregister?.(`${fieldPrefix}.modelParams.${escapeModelKey(prev.value)}`);
    }
    // Preserve run identity (id, promptConfigId, runId, ranWith) when an
    // existing Edit run switches to a prompt version with a different model,
    // so Edit updates the run in place instead of retiring/deleting it.
    const nextModel = {
      ...(prev ?? {}),
      id: prev?.id ?? getRandomId(),
      value: versionModel.value,
      providers: versionModel.providers,
      logoUrl: versionModel.logoUrl,
    };
    if (versionModel.modelDetail) {
      nextModel.modelDetail = versionModel.modelDetail;
    } else {
      delete nextModel.modelDetail;
    }
    replace([nextModel]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isPrompt, copied, readOnlyTarget, selected, versionModel]);
  const variables = useWatch({ control, name: `${fieldPrefix}.variables` });
  const mapping = useWatch({ control, name: `${fieldPrefix}.variableMapping` });
  const status = mappingStatus(variables ?? [], mapping ?? {}, mappingColumns);
  // Row 19: an agent run fills each global variable (an unconnected input of
  // the graph) from the row's column with the same name. Count the ones the
  // dataset has no column for, as production does.
  const agentVariables = useMemo(() => {
    if (isPrompt) return { names: [], total: 0, notMapped: 0 };
    const names = [
      ...new Set(
        Array.isArray(selected?.global_variables)
          ? selected.global_variables
          : [],
      ),
    ];
    const columnNames = new Set(
      (mappingColumns ?? []).map((c) => c?.name).filter(Boolean),
    );
    const notMapped = names.filter((v) => !columnNames.has(v)).length;
    return { names, total: names.length, notMapped };
  }, [isPrompt, selected, mappingColumns]);

  const versionOptions = versions.map((v) => {
    const draft = isDraftVersion(v);
    return {
      value: v.id,
      label: labelOf(v),
      chip: draft ? "Draft" : isPrompt && v.is_default ? "Default" : undefined,
      hint: isPrompt ? v.commit_message || undefined : v.commit_message,
      disabled: draft,
      disabledHint: isPrompt
        ? "Save it in Prompts to use it"
        : "Publish it in Agent Playground to use it",
    };
  });

  const models = (watchModels ?? []).filter((m) => m?.value);
  // The card as it is now, for `Try on one row` (I1 quick test config).
  const card = useWatch({ control, name: fieldPrefix });
  // The card's own version name, shown while the list does not hold it.
  const storedVersionLabel =
    selectedVersionId && card?.versionLabel
      ? isPrompt
        ? card.versionLabel
        : `v${String(card.versionLabel).replace(/^v/i, "")}`
      : null;
  const evalCount = useWatch({ control, name: "userEvalMetrics" })?.length ?? 0;
  const tryConfig = useMemo(
    () => cardRunConfig({ ...(card ?? {}), targetType: type }),
    [card, type],
  );
  const cardError = !showErrors
    ? null
    : selected && isDraftVersion(selected)
      ? `${labelOf(selected)} is a draft. Pick a saved version.`
      : isPrompt && !models.length
        ? "Add a model"
        : null;

  // L3 G8 P5: Open in Prompts opens the version picked on this card.
  const openHref = isPrompt
    ? `/dashboard/workbench/create/${prompt?.promptId}?tab=Playground${selected ? `&version=${encodeURIComponent(labelOf(selected))}` : ""}`
    : `/dashboard/agents/playground/${prompt?.agentId}/build${selectedVersionId ? `?version=${encodeURIComponent(selectedVersionId)}` : ""}`;
  // IT-R2 G1 P10: Try on one row names the real blocker with its action.
  const savedVersions = versions.filter((v) => !isDraftVersion(v));
  const onlyDrafts =
    isPrompt &&
    !promptVersions.isPending &&
    versions.length > 0 &&
    !savedVersions.length;
  const goMap = () => {
    requestMappingFocus(status.unmapped?.[0]);
    useRunExperimentStore.getState().setCurrentStep(EXPERIMENT_STEP.DATA);
  };
  // IT-R5 G1 S1: one obvious column for the one unmapped variable maps in
  // one click: a free text column named like the variable, else the only
  // free text column, else the one named like an input.
  const used = new Set(Object.values(mapping ?? {}).filter(Boolean));
  const textCols = (mappingColumns ?? []).filter(
    (c) => (!c.data_type || c.data_type === "text") && !used.has(c.id),
  );
  const want = String(status.unmapped?.[0] ?? "").toLowerCase();
  const named = (c) => String(c.name ?? "").toLowerCase();
  const fixCol =
    status.unmapped?.length === 1 && textCols.length
      ? textCols.find(
          (c) =>
            named(c) === want ||
            named(c).includes(want) ||
            want.includes(named(c)),
        ) ??
        (textCols.length === 1 ? textCols[0] : null) ??
        textCols.find((c) =>
          [...INPUT_SYNONYMS, "user_request", "request"].includes(named(c)),
        ) ??
        null
      : null;
  const useFixCol = () =>
    setValue(
      `${fieldPrefix}.variableMapping`,
      { ...(mapping ?? {}), [status.unmapped[0]]: fixCol.id },
      { shouldDirty: true },
    );
  // A draft prompt is saved as its version here, in place: the same commit
  // the Prompts page makes (SaveDraftFirstDialog.jsx), then the versions are
  // read again and the saved one is the one this card runs.
  const [savingDraft, setSavingDraft] = useState(false);
  const draftToSave = isPrompt
    ? selected && isDraftVersion(selected)
      ? selected
      : versions.find(isDraftVersion) ?? null
    : null;
  const draftLabel = draftToSave?.template_version
    ? String(draftToSave.template_version).replace(/^v/i, "V")
    : `V${savedVersions.length + 1}`;
  const saveDraft = async () => {
    if (!draftToSave || savingDraft) return;
    setSavingDraft(true);
    try {
      await axios.post(
        endpoints.develop.runPrompt.commitSavePrompt(prompt?.promptId),
        {
          message: "",
          set_default: false,
          is_draft: false,
          version_name: draftToSave.template_version,
        },
      );
      await promptVersions.refetch();
      setValue(`${fieldPrefix}.${versionField}`, draftToSave.id);
      enqueueSnackbar(`Saved ${draftLabel}`, { variant: "success" });
    } catch (error) {
      enqueueSnackbar(
        getRequestErrorMessage(
          error,
          `Couldn't save ${draftLabel}. Try again.`,
        ),
        { variant: "error" },
      );
    } finally {
      setSavingDraft(false);
    }
  };
  const tryBlocked =
    isPrompt && (onlyDrafts || (selected && isDraftVersion(selected)))
      ? {
          reason: "This prompt is a draft. Save it to use it here",
          action: `Save as ${draftLabel} and use it`,
          onAction: saveDraft,
          busy: savingDraft,
          secondaryLabel: "Open in Prompts",
          secondaryHref: openHref,
        }
      : isPrompt && !models.length
        ? {
            reason: "Pick a model",
            action: "Pick",
            onAction: () => setOpen(true),
          }
        : !selectedVersionId && savedVersions.length
          ? { reason: "Pick a version (top right of this card)" }
          : status.unmapped?.length
            ? {
                reason: unmappedBlockText(
                  status.unmapped.map((v) => `{{${v}}}`),
                ),
                action: "Go to Data",
                onAction: goMap,
                soft: true,
                fix: fixCol
                  ? { label: `Use ${fixCol.name}`, onFix: useFixCol }
                  : null,
              }
            : null;

  return (
    <Box
      sx={{
        "& > .MuiBox-root": {
          borderRadius: "6px",
          bgcolor: cardError ? "status.danger.bg" : "background.default",
        },
      }}
    >
      <RunCardShell
        icon={
          <SvgColor
            src={
              isPrompt
                ? "/assets/icons/navbar/ic_prompt.svg"
                : "/assets/icons/navbar/ic_agents.svg"
            }
            sx={{ width: 14, height: 14, color: "text.secondary" }}
          />
        }
        letters={isSurfaceShown("exp.new") && !isPrompt ? letters : []}
        title={prompt?.name}
        typeLabel={isPrompt ? "Prompt" : "Agent"}
        error={cardError}
        onRemove={onRemove}
        headerExtra={
          // A copied inline prompt has no saved version yet: it is saved
          // when the copy is.
          copied ? null : (
            <VersionMenuSelect
              value={selectedVersionId}
              options={versionOptions}
              isPending={
                seekingVersion ||
                (isPrompt ? promptVersions.isPending : agentVersions.isPending)
              }
              onChange={(v) => setValue(`${fieldPrefix}.${versionField}`, v)}
              placeholder={storedVersionLabel || "Version"}
              hasMore={Boolean(hasNextPage)}
              loadingMore={Boolean(isFetchingNextPage)}
              onLoadMore={() => fetchNextPage?.()}
            />
          )
        }
        actions={
          isSurfaceShown("exp.new") &&
          !copied && (
            <Button
              size="small"
              href={openHref}
              target="_blank"
              rel="noopener noreferrer"
              endIcon={<Iconify icon="solar:arrow-right-up-linear" width={13} />}
              sx={{ color: "status.info.fg", typography: "s2" }}
            >
              {isPrompt ? "Open in Prompts" : "Open in Agent Playground"}
            </Button>
          )
        }
      >
        {wantedMissing ? (
          <Typography
            typography="s3"
            color="warning.dark"
            data-testid="wanted-version-missing"
          >
            {`The link asked for version ${String(wantedVersion).replace(/^v/i, isPrompt ? "V" : "v")}, which ${isFetchNextPageError ? "could not be loaded" : `${prompt?.name ?? "this " + (isPrompt ? "prompt" : "agent")} does not have`}. Showing ${selected ? labelOf(selected) : "its default version"}; pick another above.`}
          </Typography>
        ) : null}
        {isPrompt ? (
          <Stack spacing={0.75}>
            {copied ? (
              <Stack spacing={0.25} data-testid="copied-prompt-messages">
                {(prompt.copiedMessages ?? []).map((message, i) => (
                  <Typography
                    key={i}
                    typography="s3"
                    color="text.secondary"
                    sx={{ whiteSpace: "pre-wrap" }}
                  >
                    {`${message?.role ?? ""}: ${copiedMessageText(message)}`}
                  </Typography>
                ))}
              </Stack>
            ) : null}
            {fields.map((field, modelIdx) => {
              const activeModel =
                watchModels?.[modelIdx]?.value === field.value
                  ? watchModels[modelIdx]
                  : field;
              const letter = letters[models.indexOf(watchModels?.[modelIdx])];
              return (
                <NewModelRenderWithParamsTool
                  key={field.id}
                  selectedModel={activeModel}
                  modelIndex={modelIdx}
                  index={index}
                  control={control}
                  setValue={setValue}
                  getValues={getValues}
                  useWatch={watch}
                  modelParamsFieldName={`${fieldPrefix}.modelParams.${escapeModelKey(activeModel?.value)}`}
                  modelType="llm"
                  fallbackParams={
                    pendingModelSwitch ? undefined : versionConfiguration
                  }
                  fallbackVersionId={
                    pendingModelSwitch ? undefined : selectedVersionId
                  }
                  fallbackParamsNote={`From ${selected?.name ?? "this version"}; change it in Prompts`}
                  voiceFieldName={`${fieldPrefix}.model.${modelIdx}.voices`}
                  fieldPrefix={fieldPrefix}
                  deleteIcon="/assets/icons/ic_close.svg"
                  leading={
                    isSurfaceShown("exp.new") && letter ? (
                      <RunLetterBadge
                        letter={letter}
                        ordinal={nextOrdinal ?? undefined}
                      />
                    ) : null
                  }
                  onRemove={
                    fields.length === 1
                      ? null
                      : () => {
                          remove(modelIdx);
                          unregister(
                            `${fieldPrefix}.modelParams.${escapeModelKey(watchModels?.[modelIdx]?.value)}`,
                          );
                        }
                  }
                />
              );
            })}
            <Box>
              <CustomModelDropdownControl
                fieldName="model"
                fieldPrefix={fieldPrefix}
                modelObjectKey={null}
                multiple
                control={control}
                openSelectModel={open}
                setOpenSelectModel={setOpen}
                showButtons
                extraParams={{ model_type: "llm" }}
                customTrigger={
                  <Button
                    size="small"
                    variant="text"
                    startIcon={
                      <SvgColor width={18} src="/assets/icons/ic_add.svg" />
                    }
                    onClick={() => setOpen(true)}
                    sx={{ px: 1 }}
                  >
                    Add model
                  </Button>
                }
                onChange={(e) => {
                  const nextModels = Array.isArray(e?.target?.value)
                    ? e.target.value
                    : [];
                  const keepKeys = new Set(
                    nextModels
                      .map((m) => m?.value)
                      .filter(Boolean)
                      .map(escapeModelKey),
                  );
                  const existingParams = getValues?.(
                    `${fieldPrefix}.modelParams`,
                  );
                  if (existingParams && typeof existingParams === "object") {
                    const removedKeys = Object.keys(existingParams).filter(
                      (key) => !keepKeys.has(key),
                    );
                    if (removedKeys.length) {
                      const nextParams = { ...existingParams };
                      removedKeys.forEach((key) => {
                        unregister?.(`${fieldPrefix}.modelParams.${key}`);
                        delete nextParams[key];
                      });
                      setValue(`${fieldPrefix}.modelParams`, nextParams, {
                        shouldDirty: true,
                      });
                    }
                  }
                  replace(nextModels);
                }}
              />
            </Box>
            {isSurfaceShown("exp.new") && (
              <ToolModesBlock
                control={control}
                setValue={setValue}
                getValues={getValues}
                fieldPrefix={fieldPrefix}
                version={selected}
                promptName={prompt?.name}
                rowCount={
                  Number.isFinite(exampleCount) ? exampleCount : undefined
                }
              />
            )}
            {isSurfaceShown("exp.new") && (
              <Stack direction="row" alignItems="center" gap={0.5}>
                <Typography typography="s3" color="text.disabled">
                  Need several steps? Build them as an agent graph:
                </Typography>
                <Button
                  size="small"
                  href={PLAYGROUND_AGENTS_PATH}
                  target="_blank"
                  rel="noopener noreferrer"
                  endIcon={<Iconify icon="solar:arrow-right-up-linear" width={11} />}
                  sx={{
                    typography: "s3",
                    px: 0.5,
                    py: 0,
                    minWidth: 0,
                    "& .MuiButton-endIcon": { ml: 0.25 },
                  }}
                >
                  Open Agent Playground
                </Button>
              </Stack>
            )}
          </Stack>
        ) : null}
        {isSurfaceShown("exp.new") && (
          <RowLimits
            control={control}
            fieldPrefix={fieldPrefix}
            disabled={limitsLocked}
          />
        )}

        {isSurfaceShown("exp.new") && (variables ?? []).length > 0 ? (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              flexWrap: "wrap",
              typography: "s2",
              color: "text.secondary",
            }}
          >
            <Iconify icon="solar:code-linear" width={13} />
            <Typography typography="s2" color="text.secondary">
              {(variables ?? []).join(", ")}
            </Typography>
            <Box
              component="span"
              sx={{
                typography: "s3",
                px: 0.75,
                py: 0.125,
                borderRadius: "4px",
                ...toneSx(status.mapped === status.total ? "pass" : "warn"),
              }}
            >
              {mappingChipLabel(status)}
            </Box>
            <Typography typography="s3" color="text.disabled">
              Map on the Data step
            </Typography>
          </Box>
        ) : null}

        {isSurfaceShown("exp.new") && !isPrompt && agentVariables.total > 0 ? (
          <Box data-testid="agent-variables">
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                flexWrap: "wrap",
              }}
            >
              <Iconify icon="solar:code-linear" width={13} />
              <Typography typography="s2" color="text.secondary">
                {agentVariables.names.join(", ")}
              </Typography>
              <Box
                component="span"
                sx={{
                  typography: "s3",
                  px: 0.75,
                  py: 0.125,
                  borderRadius: "4px",
                  ...toneSx(agentVariables.notMapped === 0 ? "pass" : "warn"),
                }}
              >
                {`${agentVariables.total - agentVariables.notMapped}/${agentVariables.total} variables mapped to dataset columns`}
              </Box>
            </Box>
            {agentVariables.notMapped > 0 ? (
              <Typography
                typography="s3"
                color="text.disabled"
                sx={{ mt: 0.5 }}
              >
                Update global variables in agent to match dataset columns.
              </Typography>
            ) : null}
          </Box>
        ) : null}

        {isSurfaceShown("exp.new") && !readOnlyTarget ? (
          <Box
            sx={{
              pt: 1,
              mt: 0.25,
              borderTop: "1px dashed",
              borderColor: "divider",
            }}
          >
            <TryOnOneRow
              datasetId={datasetId}
              config={tryConfig}
              kind={isPrompt ? "prompt" : "agent"}
              hasEvals={evalCount > 0}
              unmapped={status.unmapped}
              onMapNow={goMap}
              blocked={tryBlocked}
            />
          </Box>
        ) : null}
      </RunCardShell>
    </Box>
  );
};

export default AgentPromptRenderer;

AgentPromptRenderer.propTypes = {
  prompt: PropTypes.object,
  onRemove: PropTypes.func,
  setValue: PropTypes.func,
  control: PropTypes.object,
  index: PropTypes.number,
  getValues: PropTypes.func,
  watch: PropTypes.func,
  unregister: PropTypes.func,
  fieldPrefix: PropTypes.string,
  type: PropTypes.string,
  letters: PropTypes.arrayOf(PropTypes.string),
  showErrors: PropTypes.bool,
  readOnlyTarget: PropTypes.bool,
};
