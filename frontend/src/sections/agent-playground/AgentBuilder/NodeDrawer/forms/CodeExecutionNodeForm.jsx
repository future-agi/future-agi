import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Collapse,
  Divider,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { Controller, useFormContext, useWatch } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import Iconify from "src/components/iconify";
import { useTestRunCodeNode } from "src/api/agent-playground/agent-playground";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../../../store";
import {
  CODE_EXECUTION_LANGUAGES,
  DEFAULT_CODE_SNIPPETS,
  PORT_DIRECTION,
} from "../../../utils/constants";
import usePartialNodeUpdate from "../../hooks/usePartialNodeUpdate";
import { useSaveDraftContext } from "../../saveDraftContext";
import GenerateCodeAction from "./GenerateCodeAction";
import { isStarterCode } from "./generateCode";

function formatOutput(value) {
  if (typeof value === "string") return value;
  if (value === undefined || value === null) return "null";
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

export default function CodeExecutionNodeForm({ nodeId }) {
  const { handleSubmit, control, setValue, getValues } = useFormContext();
  const language = useWatch({ name: "language" }) || "python";

  const [testOpen, setTestOpen] = useState(false);
  const [sampleInputsJson, setSampleInputsJson] = useState("{}");
  const [inputsJsonError, setInputsJsonError] = useState(null);
  const [testResult, setTestResult] = useState(null);

  const {
    currentAgent,
    ports,
    updateNodeData,
    clearSelectedNode,
    clearValidationErrorNode,
  } = useAgentPlaygroundStoreShallow((state) => ({
    currentAgent: state.currentAgent,
    ports: state.nodes.find((n) => n.id === nodeId)?.data?.ports,
    updateNodeData: state.updateNodeData,
    clearSelectedNode: state.clearSelectedNode,
    clearValidationErrorNode: state.clearValidationErrorNode,
  }));

  // Custom input ports reach main() keyed by their display name.
  const inputNames = useMemo(
    () =>
      (ports || [])
        .filter((p) => p.direction === "input")
        .map((p) => p.display_name),
    [ports],
  );

  const { partialUpdate, isPending } = usePartialNodeUpdate();
  const { ensureDraft } = useSaveDraftContext();
  const { mutateAsync: testRunCodeNode, isPending: isTesting } =
    useTestRunCodeNode();

  const handleLanguageChange = (nextLanguage) => {
    const isStarter = isStarterCode(getValues("code"));
    setValue("language", nextLanguage, { shouldDirty: true });
    if (isStarter) {
      setValue("code", DEFAULT_CODE_SNIPPETS[nextLanguage] || "", {
        shouldDirty: true,
      });
    }
  };

  const onSave = async (data) => {
    const storeState = useAgentPlaygroundStore.getState();
    const otherNodes = storeState.nodes.filter((n) => n.id !== nodeId);
    if (otherNodes.some((n) => n.data?.label === data.name)) {
      enqueueSnackbar("A node with this name already exists", {
        variant: "error",
      });
      return;
    }

    const config = {
      language: data.language || "python",
      code: data.code,
      timeout_seconds: Number(data.timeoutSeconds) || 30,
    };
    const nodeUpdate = { label: data.name, config };
    const prevData = storeState.nodes.find((n) => n.id === nodeId)?.data;

    clearValidationErrorNode(nodeId);
    // Store the edit first: a new draft is built from the store and gives every
    // node a new id, so an edit applied afterwards would be lost.
    updateNodeData(nodeId, nodeUpdate);
    // Downstream steps reference this node's outputs by name.
    const outputNames = (prevData?.ports || [])
      .filter(
        (port) =>
          port.direction === PORT_DIRECTION.OUTPUT && port.display_name,
      )
      .map((port) => port.display_name);
    const renameInNextSteps = (from, to) => {
      if (!from || from === to || outputNames.length === 0) return;
      const currentStore = useAgentPlaygroundStore.getState();
      outputNames.forEach((output) => {
        currentStore.propagateVariableRename(nodeId, from, to, output, output);
      });
    };
    renameInNextSteps(prevData?.label, data.name);
    const goBack = () => {
      if (!prevData) return;
      updateNodeData(nodeId, { ...prevData, config: prevData.config });
      renameInNextSteps(data.name, prevData.label);
    };

    const draftResult = await ensureDraft({ skipDirtyCheck: true });
    if (draftResult === false) {
      goBack();
      return;
    }

    try {
      // A draft that was just created already contains the edit.
      if (draftResult !== "created") await partialUpdate(nodeId, nodeUpdate);
      enqueueSnackbar("Code execution node saved", { variant: "success" });
      clearSelectedNode();
    } catch (error) {
      goBack();
      enqueueSnackbar(error?.message || "Failed to save node", {
        variant: "error",
      });
    }
  };

  const handleRunTest = async () => {
    setInputsJsonError(null);
    setTestResult(null);

    let parsedInputs = {};
    if (sampleInputsJson.trim()) {
      try {
        const parsed = JSON.parse(sampleInputsJson);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          setInputsJsonError("Sample inputs must be a JSON object.");
          return;
        }
        parsedInputs = parsed;
      } catch {
        setInputsJsonError("Sample inputs must be valid JSON.");
        return;
      }
    }

    if (!currentAgent?.id || !currentAgent?.version_id) {
      setTestResult({
        ok: false,
        error: "Save the node before running a test.",
      });
      return;
    }

    try {
      const result = await testRunCodeNode({
        graphId: currentAgent.id,
        versionId: currentAgent.version_id,
        nodeId,
        inputs: parsedInputs,
      });
      setTestResult(result);
    } catch (error) {
      setTestResult({
        ok: false,
        error:
          error?.response?.data?.message ||
          error?.message ||
          "Code test run failed.",
      });
    }
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        height: "100%",
      }}
    >
      <FormTextFieldV2
        fullWidth
        size="small"
        control={control}
        fieldName="name"
        label="Node Name"
        required
      />

      <Stack direction="row" spacing={1}>
        <Select
          size="small"
          aria-label="Language"
          value={language}
          onChange={(e) => handleLanguageChange(e.target.value)}
          sx={{ width: 150 }}
        >
          {CODE_EXECUTION_LANGUAGES.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
        </Select>
        <FormTextFieldV2
          fullWidth
          size="small"
          control={control}
          fieldName="timeoutSeconds"
          label="Timeout (seconds)"
          fieldType="number"
        />
      </Stack>

      <Divider />

      <Box sx={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
        <Stack spacing={1.5}>
          <Stack spacing={0.5}>
            <Typography typography="s1_2" fontWeight="fontWeightMedium">
              Code
            </Typography>
            <Typography typography="s3" color="text.secondary">
              Define a <code>main(inputs)</code> function. Its return value is
              exposed on the <code>result</code> output port.
            </Typography>
            <Controller
              name="code"
              control={control}
              render={({ field, fieldState }) => (
                <GenerateCodeAction
                  key={nodeId}
                  getCode={() => getValues("code")}
                  onChange={field.onChange}
                  language={language}
                  inputNames={inputNames}
                >
                  <TextField
                    {...field}
                    fullWidth
                    multiline
                    minRows={10}
                    placeholder={DEFAULT_CODE_SNIPPETS[language]}
                    error={Boolean(fieldState.error)}
                    helperText={fieldState.error?.message}
                    inputProps={{
                      "aria-label": "Code",
                      spellCheck: false,
                    }}
                    sx={{
                      "& .MuiInputBase-input": {
                        fontFamily: "monospace",
                        typography: "s2",
                      },
                      "& .MuiOutlinedInput-root": {
                        bgcolor: "background.neutral",
                      },
                    }}
                  />
                </GenerateCodeAction>
              )}
            />
          </Stack>

          <Box sx={{ borderTop: 1, borderColor: "divider", pt: 1 }}>
            <Button
              size="small"
              onClick={() => setTestOpen((prev) => !prev)}
              startIcon={
                <Iconify
                  icon={
                    testOpen
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={16}
                />
              }
              sx={{ color: "text.secondary" }}
            >
              Test saved code
            </Button>

            <Collapse in={testOpen} unmountOnExit>
              <Stack spacing={1.25} sx={{ mt: 1 }}>
                <TextField
                  fullWidth
                  size="small"
                  multiline
                  minRows={3}
                  label="Sample inputs (JSON)"
                  value={sampleInputsJson}
                  onChange={(e) => setSampleInputsJson(e.target.value)}
                  error={Boolean(inputsJsonError)}
                  helperText={
                    inputsJsonError ||
                    "Runs the last saved code with these input port values."
                  }
                  inputProps={{ spellCheck: false }}
                  sx={{
                    "& .MuiInputBase-input": {
                      fontFamily: "monospace",
                    },
                  }}
                />

                <LoadingButton
                  variant="outlined"
                  size="small"
                  loading={isTesting}
                  onClick={handleRunTest}
                  sx={{ alignSelf: "flex-start" }}
                >
                  Run test
                </LoadingButton>

                {testResult && testResult.ok && (
                  <Alert severity="success" sx={{ whiteSpace: "pre-wrap" }}>
                    <Typography
                      typography="s3"
                      sx={{ fontFamily: "monospace" }}
                    >
                      {formatOutput(testResult.output)}
                    </Typography>
                    {testResult.stdout && (
                      <Typography
                        typography="s3"
                        color="text.secondary"
                        sx={{ mt: 0.5, fontFamily: "monospace" }}
                      >
                        stdout: {testResult.stdout}
                      </Typography>
                    )}
                    {testResult.execution_time != null && (
                      <Typography
                        typography="s3"
                        color="text.secondary"
                        sx={{ mt: 0.5 }}
                      >
                        {`${Number(testResult.execution_time).toFixed(2)}s`}
                      </Typography>
                    )}
                  </Alert>
                )}

                {testResult && !testResult.ok && (
                  <Alert severity="error" sx={{ whiteSpace: "pre-wrap" }}>
                    {testResult.error || "Code test run failed."}
                    {testResult.stderr ? `\n${testResult.stderr}` : ""}
                  </Alert>
                )}
              </Stack>
            </Collapse>
          </Box>
        </Stack>
      </Box>

      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          pt: 1.5,
          borderTop: 1,
          borderColor: "divider",
        }}
      >
        <LoadingButton
          type="submit"
          variant="outlined"
          size="small"
          loading={isPending}
          onClick={handleSubmit(onSave)}
        >
          Save
        </LoadingButton>
      </Box>
    </Box>
  );
}

CodeExecutionNodeForm.propTypes = {
  nodeId: PropTypes.string.isRequired,
};
