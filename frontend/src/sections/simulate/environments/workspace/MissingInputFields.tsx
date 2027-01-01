import { useRef, useState } from "react";
import type { ChangeEvent } from "react";
import {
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
import { useController, type Control } from "react-hook-form";
import Iconify from "src/components/iconify";
import type { HarnessBuildInputFieldApi } from "src/generated/api-contracts/api.schemas";
import { replayBlockProps } from "src/utils/replay-block";
import { BUILD_STOPPED_COPY as C } from "./workspace.constants";

interface MissingInputProps {
  field: HarnessBuildInputFieldApi;
  name: string;
  control: Control;
  disabled?: boolean;
}

interface TypedInputProps extends MissingInputProps {
  /** Runs after each change, so what the last attempt said about it goes. */
  onEdited: (name: string) => void;
}

const requiredRule = (
  field: HarnessBuildInputFieldApi,
  isGiven: (value: unknown) => boolean,
) => ({
  validate: (value: unknown) =>
    !field.required || isGiven(value) || `${field.label} is required.`,
});

function useTypedInput({ field, name, control, onEdited }: TypedInputProps) {
  const { field: input, fieldState } = useController({
    name,
    control,
    defaultValue: "",
    rules: requiredRule(field, (value) => Boolean(String(value ?? "").trim())),
  });
  return {
    inputRef: input.ref,
    value: input.value ?? "",
    errorText: fieldState.error?.message || "",
    onChange: (event: ChangeEvent<HTMLInputElement>) => {
      input.onChange(event.target.value);
      onEdited(name);
    },
  };
}

export function MissingFileInput({
  field,
  name,
  control,
  disabled,
  onSelectFile,
}: MissingInputProps & {
  onSelectFile: (field: HarnessBuildInputFieldApi, file: File) => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const {
    field: { value: uploaded, ref: buttonRef },
    fieldState,
  } = useController({
    name,
    control,
    defaultValue: null,
    rules: requiredRule(field, (file) =>
      Boolean((file as { secret_ref?: string } | null)?.secret_ref),
    ),
  });
  const errorText = fieldState.error?.message;
  const types = field.validation?.accept;
  const accept = Array.isArray(types) ? types.join(",") : ".json";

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
          ref={buttonRef}
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={() => inputRef.current?.click()}
          startIcon={<Iconify icon="solar:upload-linear" width={13} />}
          sx={{ color: "text.primary", borderColor: "divider" }}
        >
          {uploaded ? C.missingInput.replaceFile : C.missingInput.uploadFile}
        </Button>
        {uploaded && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Iconify
              icon="solar:check-circle-linear"
              width={13}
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

export function MissingChoiceInput({
  field,
  name,
  control,
  disabled,
  onEdited,
}: TypedInputProps) {
  const { inputRef, value, errorText, onChange } = useTypedInput({
    field,
    name,
    control,
    onEdited,
  });

  return (
    <FormControl error={Boolean(errorText)} disabled={disabled}>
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
      <RadioGroup value={value} onChange={onChange} sx={{ mt: 0.75 }}>
        {field.options?.map((opt, index) => (
          <FormControlLabel
            key={opt.value || opt.label}
            value={opt.value || opt.label}
            control={
              <Radio
                size="small"
                inputRef={index === 0 ? inputRef : undefined}
              />
            }
            label={
              <Box>
                <Typography sx={{ typography: "s2", color: "text.primary" }}>
                  {opt.label}
                </Typography>
                {opt.description && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {opt.description}
                  </Typography>
                )}
              </Box>
            }
          />
        ))}
      </RadioGroup>
      {errorText && <FormHelperText sx={{ mx: 0 }}>{errorText}</FormHelperText>}
    </FormControl>
  );
}

export function MissingTextInput({
  field,
  name,
  control,
  disabled,
  onEdited,
}: TypedInputProps) {
  const { inputRef, value, errorText, onChange } = useTypedInput({
    field,
    name,
    control,
    onEdited,
  });
  const [isVisible, setIsVisible] = useState(false);
  const isSecret = field.kind === "secret" || field.sensitive;
  const isMultiline =
    field.kind === "text" || field.key === "target_system_prompt";
  const helperParts = [
    errorText,
    !errorText && field.description,
    !errorText && field.source_location
      ? `Source: ${field.source_location}`
      : null,
  ].filter(Boolean);

  return (
    <TextField
      size="small"
      fullWidth
      required={Boolean(field.required)}
      disabled={disabled}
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
      inputRef={inputRef}
      value={value}
      onChange={onChange}
      error={Boolean(errorText)}
      helperText={helperParts.join(" · ") || undefined}
      {...(isSecret || field.kind === "env_var" ? replayBlockProps() : {})}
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
                    onClick={() => setIsVisible((shown) => !shown)}
                    edge="end"
                  >
                    <Iconify
                      icon={
                        isVisible
                          ? "solar:eye-closed-linear"
                          : "solar:eye-linear"
                      }
                      width={14}
                    />
                  </IconButton>
                </InputAdornment>
              ),
            }
          : undefined
      }
    />
  );
}
