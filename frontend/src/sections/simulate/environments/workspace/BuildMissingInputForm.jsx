import PropTypes from "prop-types";
import { useMemo } from "react";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useForm } from "react-hook-form";
import Iconify from "src/components/iconify";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import {
  useResumeBuild,
  useRetryBuild,
} from "src/api/simulate-environments/retryBuild";
import ViewerLock from "../components/ViewerLock";
import { refusalText } from "./evals/refusalText";
import {
  MissingChoiceInput,
  MissingFileInput,
  MissingTextInput,
} from "./MissingInputFields";
import { BUILD_STOPPED_COPY as C, WORKSPACE_COPY } from "./workspace.constants";

function formatFieldError(value) {
  if (Array.isArray(value)) {
    return value.filter(Boolean).map(String).join(" ");
  }
  if (typeof value === "string") return value;
  return value != null ? String(value) : "";
}

function extractValidationErrors(error) {
  // HostedHarnessError.as_dict() spreads details flat onto the response body,
  // and the axios interceptor spreads response.data flat onto the rejected error.
  const fieldErrors =
    error?.field_errors &&
    typeof error.field_errors === "object" &&
    !Array.isArray(error.field_errors)
      ? error.field_errors
      : {};
  const probes = Array.isArray(error?.probes) ? error.probes : [];
  return { fieldErrors, probes };
}

// What a refused resume says: about fields on screen, about ones that aren't,
// and in the banner above them.
function readRefusal(error, fields) {
  const { fieldErrors, probes } = extractValidationErrors(error);
  const shown = new Set(fields.map((item) => item.key));
  const messages = Object.entries(fieldErrors)
    .map(([key, value]) => ({ key, message: formatFieldError(value).trim() }))
    .filter(({ message }) => message);
  const matched = messages.filter(({ key }) => shown.has(key));
  const unmatched = messages.filter(({ key }) => !shown.has(key));
  const failedProbe = probes.find((item) => item && item.ok === false);
  const serverSummary = failedProbe?.message || refusalText(error, "");
  const fallbackBanner =
    matched.length > 0
      ? C.missingInput.validationFailed
      : C.missingInput.requestFailed;
  return {
    matched,
    unmatched,
    banner: serverSummary || (unmatched.length > 0 ? "" : fallbackBanner),
  };
}

const inputName = ({ key }) =>
  `inputs.${key.replace(/\W/g, (char) => `$${char.charCodeAt(0)}`)}`;

export default function BuildMissingInputForm({
  envId,
  inputRequest,
  resumeFrom = null,
  canEdit = true,
}) {
  const fields = useMemo(
    () => (Array.isArray(inputRequest?.fields) ? inputRequest.fields : []),
    [inputRequest],
  );
  const effectiveStage = resumeFrom || inputRequest?.resume_stage || "start";
  const {
    control,
    handleSubmit,
    getValues,
    setValue,
    getFieldState,
    setError,
    clearErrors,
    formState: { errors },
  } = useForm({
    // An error stays only until its field is edited; submitting checks again.
    reValidateMode: "onSubmit",
  });
  const bannerError = errors.root?.message || "";
  const unmatchedFieldErrors = errors.root?.unmatched || [];

  const resume = useResumeBuild(envId);
  const retry = useRetryBuild(envId);
  const uploadSecretFile = useUploadSecretFile({ gcTime: 0 });

  const hasSecretField = fields.some(
    (item) => item.kind === "secret" || item.kind === "file" || item.sensitive,
  );

  const handleEdited = (name) => {
    if (getFieldState(name).error) clearErrors(name);
    if (errors.root) clearErrors("root");
  };

  const handleFileSelect = (field, file) => {
    const environmentName =
      field.key === "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        ? "GOOGLE_APPLICATION_CREDENTIALS"
        : field.key;
    uploadSecretFile.mutate(
      { file, environmentName },
      {
        onSuccess: (result) => {
          setValue(inputName(field), result);
          clearErrors(inputName(field));
        },
        onError: (error) =>
          setError(inputName(field), {
            message: refusalText(error, C.missingInput.uploadFailed),
          }),
      },
    );
  };

  const sendInputs = () => {
    const secretValues = {};
    const envValues = {};
    const secretFiles = {};
    const agentConfig = {};
    const answers = {};

    fields.forEach((field) => {
      const given = getValues(inputName(field));
      if (field.kind === "file") {
        if (given?.secret_ref) secretFiles[field.key] = given.secret_ref;
        return;
      }
      const raw = String(given ?? "").trim();
      if (!raw) return;
      if (field.kind === "secret" || field.sensitive)
        secretValues[field.key] = raw;
      else if (field.kind === "env_var") envValues[field.key] = raw;
      else if (field.kind === "agent_config") agentConfig[field.key] = raw;
      else answers[field.key] = raw;
    });

    resume.mutate(
      {
        secret_values: secretValues,
        env_values: envValues,
        secret_files: secretFiles,
        agent_config: agentConfig,
        answers,
      },
      {
        onSuccess: (data) => {
          enqueueSnackbar(
            C.missingInput.resumedToast(
              data?.resume_from || effectiveStage,
              data?.new_agent_version_number,
            ),
            { variant: "success" },
          );
        },
        onError: (error) => {
          const { matched, unmatched, banner } = readRefusal(error, fields);
          matched.forEach(({ key, message }) =>
            setError(inputName({ key }), { message }),
          );
          setError("root", { message: banner, unmatched });
        },
      },
    );
  };
  const submit = handleSubmit(sendInputs, () =>
    setError("root", { message: C.missingInput.validationFailed }),
  );

  const handleStartOver = () => {
    retry.mutate(
      { startOver: true },
      {
        onError: (error) =>
          enqueueSnackbar(refusalText(error, C.retryFailed), {
            variant: "error",
          }),
      },
    );
  };

  const busy =
    resume.isPending || retry.isPending || uploadSecretFile.isPending;

  return (
    <Box
      component="form"
      onSubmit={submit}
      data-testid="build-missing-input-form"
      sx={{
        borderTop: "1px solid",
        borderColor: "divider",
        px: 2,
        py: 1.5,
        bgcolor: "surface.s3",
      }}
    >
      <Stack spacing={1.5}>
        {(bannerError || unmatchedFieldErrors.length > 0) && (
          <Alert severity="error" role="alert">
            {unmatchedFieldErrors.length === 0 ? (
              bannerError
            ) : (
              <Stack spacing={0.5}>
                {bannerError && (
                  <Typography sx={{ typography: "s2", color: "inherit" }}>
                    {bannerError}
                  </Typography>
                )}
                {unmatchedFieldErrors.map(({ key, message }) => (
                  <Typography
                    key={key}
                    sx={{ typography: "s3", color: "inherit" }}
                  >
                    {`${key}: ${message}`}
                  </Typography>
                ))}
              </Stack>
            )}
          </Alert>
        )}

        {fields.map((field) => {
          const shared = {
            field,
            name: inputName(field),
            control,
            disabled: !canEdit || busy,
          };
          if (field.kind === "file") {
            return (
              <MissingFileInput
                key={field.key}
                {...shared}
                onSelectFile={handleFileSelect}
              />
            );
          }
          const Input =
            field.kind === "choice" &&
            Array.isArray(field.options) &&
            field.options.length > 0
              ? MissingChoiceInput
              : MissingTextInput;
          return <Input key={field.key} {...shared} onEdited={handleEdited} />;
        })}

        {hasSecretField && (
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Iconify
              icon="solar:shield-check-linear"
              width={13}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {C.missingInput.secretHint}
            </Typography>
          </Stack>
        )}

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1.5}
          flexWrap="wrap"
        >
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
            <span>
              <Button
                type="submit"
                size="small"
                variant="contained"
                color="primary"
                disabled={!canEdit || busy}
                startIcon={<Iconify icon="solar:play-linear" width={13} />}
              >
                {resume.isPending
                  ? C.missingInput.submitting
                  : C.missingInput.submitLabel(effectiveStage)}
              </Button>
            </span>
          </ViewerLock>

          {inputRequest?.allow_start_over !== false &&
            effectiveStage !== "start" && (
              <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
                <span>
                  <Button
                    type="button"
                    size="small"
                    variant="outlined"
                    disabled={!canEdit || busy}
                    onClick={handleStartOver}
                    startIcon={
                      <Iconify icon="solar:restart-linear" width={13} />
                    }
                    sx={{ color: "text.secondary" }}
                  >
                    {C.startOver}
                  </Button>
                </span>
              </ViewerLock>
            )}
        </Stack>
      </Stack>
    </Box>
  );
}

BuildMissingInputForm.propTypes = {
  envId: PropTypes.string.isRequired,
  inputRequest: PropTypes.shape({
    reason_code: PropTypes.string,
    failed_stage: PropTypes.string,
    resume_stage: PropTypes.string,
    summary: PropTypes.string,
    allow_start_over: PropTypes.bool,
    allow_cancel: PropTypes.bool,
    fields: PropTypes.arrayOf(PropTypes.object),
  }).isRequired,
  resumeFrom: PropTypes.oneOf([
    "start",
    "world",
    "scenarios",
    "validation",
    "checks",
    null,
  ]),
  canEdit: PropTypes.bool,
};
