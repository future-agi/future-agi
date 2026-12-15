import PropTypes from "prop-types";
import { useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  FormControl,
  FormControlLabel,
  FormHelperText,
  IconButton,
  InputAdornment,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import {
  useResumeBuild,
  useRetryBuild,
} from "src/api/simulate-environments/retryBuild";
import ViewerLock from "../components/ViewerLock";
import { refusalText } from "./evals/refusalText";
import { BUILD_STOPPED_COPY as C, WORKSPACE_COPY } from "./workspace.constants";

function formatFieldError(value) {
  if (Array.isArray(value)) {
    return value.filter(Boolean).map(String).join(" ");
  }
  if (typeof value === "string") return value;
  return value != null ? String(value) : "";
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function extractValidationErrors(error) {
  // HostedHarnessError.as_dict() spreads details flat onto the response body,
  // and the axios interceptor spreads response.data flat onto the rejected error.
  const nested = isPlainObject(error?.details)
    ? error.details
    : isPlainObject(error?.response?.data)
      ? error.response.data
      : null;
  const fieldErrors = isPlainObject(error?.field_errors)
    ? error.field_errors
    : isPlainObject(nested?.field_errors)
      ? nested.field_errors
      : {};
  const probes = Array.isArray(error?.probes)
    ? error.probes
    : Array.isArray(nested?.probes)
      ? nested.probes
      : [];
  return { fieldErrors, probes };
}

function FileInputField({
  field,
  uploaded,
  errorText,
  disabled,
  uploading,
  onSelectFile,
}) {
  const inputRef = useRef(null);
  const accept = Array.isArray(field.validation?.accept)
    ? field.validation.accept.join(",")
    : ".json";

  return (
    <Box>
      <Typography
        sx={{ typography: "s2", fontWeight: 500, color: "text.primary" }}
      >
        {field.label}
        {field.required ? " *" : ""}
      </Typography>
      {field.description && (
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
          {field.description}
        </Typography>
      )}
      <Stack direction="row" alignItems="center" spacing={1.25} sx={{ mt: 1 }}>
        <input
          ref={inputRef}
          type="file"
          accept={accept}
          hidden
          data-testid={`missing-input-file-${field.key}`}
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) onSelectFile(field, file);
            event.target.value = "";
          }}
        />
        <Button
          size="small"
          variant="outlined"
          disabled={disabled || uploading}
          onClick={() => inputRef.current?.click()}
          startIcon={<Iconify icon="solar:upload-linear" width={14} />}
          sx={{ color: "text.primary", borderColor: "divider" }}
        >
          {uploaded ? C.missingInput.replaceFile : C.missingInput.uploadFile}
        </Button>
        {uploaded && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Iconify
              icon="solar:check-circle-linear"
              width={14}
              sx={{ color: "status.success.fg" }}
            />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {C.missingInput.uploadedFile(uploaded.name)}
            </Typography>
          </Stack>
        )}
      </Stack>
      {errorText && (
        <FormHelperText error sx={{ mx: 0, mt: 0.5 }}>
          {errorText}
        </FormHelperText>
      )}
    </Box>
  );
}

FileInputField.propTypes = {
  field: PropTypes.object.isRequired,
  uploaded: PropTypes.shape({
    name: PropTypes.string,
    secret_ref: PropTypes.object,
  }),
  errorText: PropTypes.string,
  disabled: PropTypes.bool,
  uploading: PropTypes.bool,
  onSelectFile: PropTypes.func.isRequired,
};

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
  const [values, setValues] = useState({});
  const [revealed, setRevealed] = useState({});
  const [uploadedFiles, setUploadedFiles] = useState({});
  const [fieldErrors, setFieldErrors] = useState({});
  const [unmatchedFieldErrors, setUnmatchedFieldErrors] = useState([]);
  const [bannerError, setBannerError] = useState("");
  const [uploadingKey, setUploadingKey] = useState(null);

  const resume = useResumeBuild(envId);
  const retry = useRetryBuild(envId);
  const uploadSecretFile = useUploadSecretFile({ gcTime: 0 });

  const hasSecretField = fields.some(
    (item) => item.kind === "secret" || item.kind === "file" || item.sensitive,
  );

  const handleChange = (key, nextValue) => {
    setValues((prev) => ({ ...prev, [key]: nextValue }));
    if (fieldErrors[key]) {
      setFieldErrors((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
    if (bannerError) setBannerError("");
    if (unmatchedFieldErrors.length > 0) setUnmatchedFieldErrors([]);
  };

  const handleFileSelect = (field, file) => {
    setUploadingKey(field.key);
    const environmentName =
      field.key === "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        ? "GOOGLE_APPLICATION_CREDENTIALS"
        : field.key;
    uploadSecretFile.mutate(
      { file, environmentName },
      {
        onSuccess: (result) => {
          setUploadedFiles((prev) => ({ ...prev, [field.key]: result }));
          setFieldErrors((prev) => {
            const next = { ...prev };
            delete next[field.key];
            return next;
          });
          setUploadingKey(null);
        },
        onError: (error) => {
          setFieldErrors((prev) => ({
            ...prev,
            [field.key]: refusalText(error, C.missingInput.uploadFailed),
          }));
          setUploadingKey(null);
        },
      },
    );
  };

  const handleSubmit = (event) => {
    event.preventDefault();
    const secretValues = {};
    const envValues = {};
    const secretFiles = {};
    const agentConfig = {};
    const answers = {};
    const clientErrors = {};

    fields.forEach((field) => {
      if (field.kind === "file") {
        const staged = uploadedFiles[field.key];
        if (staged?.secret_ref) {
          secretFiles[field.key] = staged.secret_ref;
        } else if (field.required) {
          clientErrors[field.key] = `${field.label} is required.`;
        }
        return;
      }
      const raw = String(values[field.key] ?? "").trim();
      if (!raw) {
        if (field.required) {
          clientErrors[field.key] = `${field.label} is required.`;
        }
        return;
      }
      if (field.kind === "secret" || field.sensitive)
        secretValues[field.key] = raw;
      else if (field.kind === "env_var") envValues[field.key] = raw;
      else if (field.kind === "agent_config") agentConfig[field.key] = raw;
      else answers[field.key] = raw;
    });

    if (Object.keys(clientErrors).length > 0) {
      setFieldErrors(clientErrors);
      setUnmatchedFieldErrors([]);
      setBannerError(C.missingInput.validationFailed);
      return;
    }

    setFieldErrors({});
    setUnmatchedFieldErrors([]);
    setBannerError("");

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
          const { fieldErrors: serverFieldErrors, probes } =
            extractValidationErrors(error);
          const renderedKeys = new Set(fields.map((item) => item.key));
          const matchedFieldErrors = {};
          const unmatched = [];
          Object.entries(serverFieldErrors).forEach(([key, rawValue]) => {
            const text = formatFieldError(rawValue).trim();
            if (!text) return;
            if (renderedKeys.has(key)) {
              matchedFieldErrors[key] = text;
            } else {
              unmatched.push({ key, message: text });
            }
          });
          setFieldErrors(matchedFieldErrors);
          setUnmatchedFieldErrors(unmatched);
          const failedProbe = probes.find((item) => item && item.ok === false);
          const serverSummary = failedProbe?.message || refusalText(error, "");
          const fallbackBanner =
            Object.keys(matchedFieldErrors).length > 0
              ? C.missingInput.validationFailed
              : C.missingInput.requestFailed;
          setBannerError(
            serverSummary || (unmatched.length > 0 ? "" : fallbackBanner),
          );
        },
      },
    );
  };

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

  const busy = resume.isPending || retry.isPending || Boolean(uploadingKey);

  return (
    <Box
      component="form"
      onSubmit={handleSubmit}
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
          const err = fieldErrors[field.key] || "";
          if (field.kind === "file") {
            return (
              <FileInputField
                key={field.key}
                field={field}
                uploaded={uploadedFiles[field.key]}
                errorText={err}
                disabled={!canEdit || busy}
                uploading={uploadingKey === field.key}
                onSelectFile={handleFileSelect}
              />
            );
          }

          if (
            field.kind === "choice" &&
            Array.isArray(field.options) &&
            field.options.length > 0
          ) {
            return (
              <FormControl
                key={field.key}
                error={Boolean(err)}
                disabled={!canEdit || busy}
              >
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.primary",
                  }}
                >
                  {field.label}
                  {field.required ? " *" : ""}
                </Typography>
                {field.description && (
                  <Typography
                    sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
                  >
                    {field.description}
                  </Typography>
                )}
                <RadioGroup
                  value={values[field.key] ?? ""}
                  onChange={(event) =>
                    handleChange(field.key, event.target.value)
                  }
                  sx={{ mt: 0.75 }}
                >
                  {field.options.map((opt) => (
                    <FormControlLabel
                      key={opt.value || opt.label}
                      value={opt.value || opt.label}
                      control={<Radio size="small" />}
                      label={
                        <Box>
                          <Typography
                            sx={{ typography: "s2", color: "text.primary" }}
                          >
                            {opt.label}
                          </Typography>
                          {opt.description && (
                            <Typography
                              sx={{ typography: "s3", color: "text.tertiary" }}
                            >
                              {opt.description}
                            </Typography>
                          )}
                        </Box>
                      }
                    />
                  ))}
                </RadioGroup>
                {err && <FormHelperText sx={{ mx: 0 }}>{err}</FormHelperText>}
              </FormControl>
            );
          }

          const isSecret = field.kind === "secret" || field.sensitive;
          const isVisible = Boolean(revealed[field.key]);
          const isMultiline =
            field.kind === "text" || field.key === "target_system_prompt";
          const helperParts = [
            err,
            !err && field.description,
            !err && field.source_location
              ? `Source: ${field.source_location}`
              : null,
          ].filter(Boolean);

          return (
            <TextField
              key={field.key}
              size="small"
              fullWidth
              required={Boolean(field.required)}
              disabled={!canEdit || busy}
              multiline={isMultiline}
              minRows={isMultiline ? 3 : undefined}
              type={isSecret && !isVisible ? "password" : "text"}
              label={field.label}
              placeholder={
                field.key === "phone_number"
                  ? "+14155550100"
                  : isSecret
                    ? `Enter ${field.key}`
                    : field.key
              }
              value={values[field.key] ?? ""}
              onChange={(event) => handleChange(field.key, event.target.value)}
              error={Boolean(err)}
              helperText={helperParts.join(" · ") || undefined}
              inputProps={{
                "data-testid": `missing-input-field-${field.key}`,
                autoComplete: isSecret ? "new-password" : "off",
              }}
              InputProps={
                isSecret
                  ? {
                      endAdornment: (
                        <InputAdornment position="end">
                          <IconButton
                            size="small"
                            aria-label={isVisible ? "Hide value" : "Show value"}
                            onClick={() =>
                              setRevealed((prev) => ({
                                ...prev,
                                [field.key]: !prev[field.key],
                              }))
                            }
                            edge="end"
                          >
                            <Iconify
                              icon={
                                isVisible
                                  ? "solar:eye-closed-linear"
                                  : "solar:eye-linear"
                              }
                              width={16}
                            />
                          </IconButton>
                        </InputAdornment>
                      ),
                    }
                  : undefined
              }
            />
          );
        })}

        {hasSecretField && (
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Iconify
              icon="solar:shield-check-linear"
              width={14}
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
                startIcon={<Iconify icon="solar:play-linear" width={14} />}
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
                    variant="text"
                    disabled={!canEdit || busy}
                    onClick={handleStartOver}
                    startIcon={
                      <Iconify icon="solar:restart-linear" width={14} />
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
