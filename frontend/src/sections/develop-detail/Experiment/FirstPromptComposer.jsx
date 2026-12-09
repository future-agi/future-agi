import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip";
import CustomModelDropdown from "src/components/custom-model-dropdown/CustomModelDropdown";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import RunCardShell from "./RunCardShell";
import { useExperimentForm } from "./ExperimentFormContext";
import {
  firstPromptBody,
  firstPromptIssues,
  insertToken,
  modelNameOf,
  defaultPromptName,
  savedPromptOf,
  starterMessage,
  unknownVariables,
  unknownVariablesLine,
  variableToken,
} from "./firstPromptModel";

/**
 * Write a prompt in the New experiment wizard (JRN-EXP-NO-PROMPT-DEADEND).
 * Opened from the Prompt picker's `Write a prompt here`: a
 * name (the experiment's name plus `prompt`), a model, optional instructions and the message, with the dataset's
 * columns one click away as `{{variables}}`. Save stores it as a real prompt
 * (firstPromptModel.js says why) and hands it back as a run, the same card a
 * saved prompt makes. Nothing is sent until it can run on this dataset.
 */
// The fill belongs to the input box, not to the whole field: on the field it
// painted a band behind each label.
const fieldSx = { "& .MuiOutlinedInput-root": { bgcolor: "background.paper" } };

// One treatment for a field that cannot be saved yet: its message under the
// field in the error colour. The label and the outline stay neutral.
const fieldIssue = (shown, text) => ({
  helperText: shown ? text : undefined,
  FormHelperTextProps: { sx: { color: "error.main", mx: 0 } },
  inputProps: { "aria-invalid": shown ? "true" : "false" },
});

const FirstPromptComposer = ({ onSaved, onCancel }) => {
  const { mappingColumns, datasetName, inputColumn } = useExperimentForm();
  const columns = useMemo(
    () => (mappingColumns ?? []).filter((c) => String(c?.name ?? "").trim()),
    [mappingColumns],
  );
  const id = useId();
  const [name, setName] = useState(() => defaultPromptName(datasetName));
  // A name nobody typed follows the dataset once it has loaded.
  const nameTyped = useRef(false);
  useEffect(() => {
    if (!nameTyped.current) setName(defaultPromptName(datasetName));
  }, [datasetName]);
  const [model, setModel] = useState(null);
  const [instructions, setInstructions] = useState("");
  const [message, setMessage] = useState(() => starterMessage(inputColumn));
  const [tried, setTried] = useState(false);
  // The model list is open: its own panel carries the state, not the field.
  const [modelsOpen, setModelsOpen] = useState(false);
  const instructionsRef = useRef(null);
  const messageRef = useRef(null);
  // The field a column chip writes into: the last one the user was in.
  const lastField = useRef("message");
  const queryClient = useQueryClient();

  const save = useMutation({
    mutationFn: async ({ body, picked }) => {
      const res = await axios.post(
        endpoints.develop.runPrompt.createPromptDraft,
        body,
      );
      const saved = savedPromptOf(res?.data?.result, picked, body.name);
      if (!saved) throw new Error("The prompt was not saved. Try again.");
      return saved;
    },
    // The card says why a save failed; no second, generic toast.
    meta: { errorHandled: true },
    onSuccess: (saved) => {
      // The Prompt picker lists it from now on.
      queryClient.invalidateQueries({ queryKey: ["prompts"] });
      onSaved(saved);
    },
  });
  const busy = save.isPending;

  // Start in the message once the picker that opened this has closed.
  useEffect(() => {
    const t = setTimeout(() => {
      const el = messageRef.current;
      if (!el || typeof el.focus !== "function") return;
      el.focus();
      const end = String(el.value ?? "").length;
      el.setSelectionRange?.(end, end);
    }, 250);
    return () => clearTimeout(t);
  }, []);

  const missing = firstPromptIssues({ name, model, message });
  const nameIssue = tried && !name.trim();
  const messageIssue = tried && !message.trim();
  const modelError = tried && !modelNameOf(model) && !modelsOpen;
  const unknown = unknownVariables([instructions, message], columns);

  const insertColumn = (column) => {
    const inInstructions = lastField.current === "instructions";
    const el = inInstructions ? instructionsRef.current : messageRef.current;
    const next = insertToken(
      inInstructions ? instructions : message,
      variableToken(column.name),
      el?.selectionStart,
      el?.selectionEnd,
    );
    if (inInstructions) setInstructions(next.text);
    else setMessage(next.text);
    // Keep typing where the column went in.
    window.requestAnimationFrame?.(() => {
      el?.focus?.();
      el?.setSelectionRange?.(next.caret, next.caret);
    });
  };

  const submit = () => {
    setTried(true);
    if (busy || missing.length || unknown.length) return;
    save.mutate({
      body: firstPromptBody({ name, model, instructions, message }),
      picked: model,
    });
  };

  return (
    <RunCardShell
      icon={
        <SvgColor
          src="/assets/icons/navbar/ic_prompt.svg"
          sx={{ width: 16, height: 16, color: "text.secondary" }}
        />
      }
      title="New prompt"
    >
      <Stack spacing={1.25} data-testid="first-prompt-composer">
        {/* What a {{column}} does, in words, with one of this dataset's
            own columns as the example. */}
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="first-prompt-help"
        >
          {[
            "Write the message to send for each row.",
            columns.length
              ? `Where you put ${variableToken(columns[0].name)}, each row puts in its own ${columns[0].name}. Click a column below to add one.`
              : null,
            "Saving adds the prompt to Prompts and to this experiment as a run.",
          ]
            .filter(Boolean)
            .join(" ")}
        </Typography>
        {/* Always wrapped (an empty title shows nothing), so typing never
            remounts the field. */}
        <CustomTooltip
          show
          title={name.trim() ? name : ""}
          placement="top-start"
          size="small"
        >
          <TextField
            id={`${id}-name`}
            size="small"
            fullWidth
            label="Prompt name"
            value={name}
            disabled={busy}
            {...fieldIssue(nameIssue, "Give the prompt a name")}
            onChange={(e) => {
              nameTyped.current = true;
              setName(e.target.value);
            }}
            // Enter must not submit the wizard's form from this field.
            onKeyDown={(e) => {
              if (e.key === "Enter") e.preventDefault();
            }}
            sx={fieldSx}
          />
        </CustomTooltip>
        <Box
          data-testid="first-prompt-model-field"
          data-error={modelError ? "true" : "false"}
          sx={{
            border: "1px solid",
            borderColor: modelError ? "error.main" : "divider",
            borderRadius: 0.5,
            bgcolor: "background.paper",
            px: 1.5,
            py: 1,
          }}
        >
          <CustomModelDropdown
            isModalContainer
            hoverPlacement="bottom-start"
            buttonTitle="Pick a model"
            value={model?.model_name ?? ""}
            modelDetail={model ?? {}}
            disabledClick={busy}
            extraParams={{ model_type: "llm" }}
            preselectManaged
            onOpenChange={setModelsOpen}
            onChange={(e) =>
              setModel(e?.target?.value?.model_name ? e.target.value : null)
            }
          />
        </Box>
        {modelError ? (
          <Typography
            typography="s1"
            color="error.main"
            data-testid="first-prompt-model-error"
          >
            Choose a model to run this prompt.
          </Typography>
        ) : null}
        <TextField
          id={`${id}-instructions`}
          size="small"
          fullWidth
          multiline
          minRows={2}
          maxRows={8}
          label="Instructions (optional)"
          placeholder="e.g. You answer customer questions in two sentences."
          value={instructions}
          disabled={busy}
          inputRef={instructionsRef}
          onFocus={() => {
            lastField.current = "instructions";
          }}
          onChange={(e) => setInstructions(e.target.value)}
          sx={fieldSx}
        />
        <TextField
          id={`${id}-message`}
          size="small"
          fullWidth
          multiline
          minRows={3}
          maxRows={12}
          label="Message"
          placeholder={`e.g. Answer this question: ${variableToken(
            inputColumn || "question",
          )}`}
          value={message}
          disabled={busy}
          {...fieldIssue(messageIssue, "Write the message to send")}
          inputRef={messageRef}
          onFocus={() => {
            lastField.current = "message";
          }}
          onChange={(e) => setMessage(e.target.value)}
          sx={fieldSx}
        />
        {columns.length ? (
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            gap={0.5}
            data-testid="first-prompt-columns"
          >
            <Typography typography="s3" color="text.secondary">
              Add a column:
            </Typography>
            {columns.map((c) => (
              <Chip
                key={c.id ?? c.name}
                size="small"
                variant="outlined"
                label={variableToken(c.name)}
                disabled={busy}
                // Keep the caret in the field the column goes into.
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => insertColumn(c)}
              />
            ))}
          </Stack>
        ) : (
          <Typography typography="s3" color="text.secondary">
            This dataset has no columns to add as variables.
          </Typography>
        )}
        {unknown.length ? (
          <Typography
            typography="s2"
            color="warning.dark"
            data-testid="first-prompt-unknown"
          >
            {unknownVariablesLine(unknown)}
          </Typography>
        ) : null}
        {save.isError ? (
          <Alert severity="error">
            {getRequestErrorMessage(
              save.error,
              "Couldn't save the prompt. Try again.",
            )}
          </Alert>
        ) : null}
        <Stack
          alignItems="flex-start"
          gap={0.5}
          data-testid="first-prompt-save-block"
        >
          <Stack direction="row" alignItems="center" gap={1}>
            <LoadingButton
              variant="outlined"
              color="primary"
              loading={busy}
              onClick={submit}
            >
              Save and add run
            </LoadingButton>
            <Button
              size="small"
              color="inherit"
              disabled={busy}
              onClick={onCancel}
            >
              Cancel
            </Button>
          </Stack>
          <Typography
            typography="s3"
            color="text.secondary"
            data-testid="first-prompt-save-explainer"
          >
            Saves this run and lets you add another before you continue.
          </Typography>
        </Stack>
      </Stack>
    </RunCardShell>
  );
};

FirstPromptComposer.propTypes = {
  onSaved: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

export default FirstPromptComposer;
