import { type ReactNode, useId } from "react";
import {
  Box,
  type SxProps,
  TextField,
  type TextFieldProps,
  type Theme,
  Typography,
} from "@mui/material";
import { INPUT_SX, T12 } from "../../drawerStyles";
import { Helper } from "./formText";

export interface FieldProps {
  label?: ReactNode;
  required?: boolean;
  helper?: ReactNode;
  error?: ReactNode;
  mono?: boolean;
  multiline?: boolean;
  minRows?: number;
  disabled?: boolean;
  value?: string;
  onChange: (value: string) => void;
  placeholder?: string;
  type?: string;
  inputProps?: TextFieldProps["inputProps"];
  sx?: SxProps<Theme>;
}

/** A labelled 28px input with its helper line. */
export function Field({
  label,
  required,
  helper,
  error,
  mono,
  multiline,
  minRows = 2,
  disabled,
  value,
  onChange,
  placeholder,
  type,
  inputProps,
  sx,
}: FieldProps) {
  const autoId = useId();
  const inputId = inputProps?.id || autoId;
  return (
    <Box sx={{ minWidth: 0, ...sx }}>
      {label && (
        <Typography
          component="label"
          htmlFor={inputId}
          sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.5 }}
        >
          {label}
          {required && (
            <Box
              component="span"
              aria-hidden="true"
              sx={{ color: "error.main", ml: 0.5 }}
            >
              *
            </Box>
          )}
        </Typography>
      )}
      <TextField
        fullWidth
        size="small"
        disabled={disabled}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        type={type}
        multiline={multiline}
        minRows={multiline ? minRows : undefined}
        error={!!error}
        autoComplete={type === "password" ? "new-password" : "off"}
        inputProps={{
          "aria-label": typeof label === "string" ? label : undefined,
          ...(required && { "aria-required": true }),
          spellCheck: false,
          ...inputProps,
          id: inputId,
        }}
        sx={{
          ...INPUT_SX,
          ...(mono
            ? {}
            : {
                "& .MuiInputBase-input": {
                  fontFamily: "inherit",
                  py: 0.75,
                  px: 1,
                  ...T12,
                },
              }),
        }}
      />
      <Helper error={!!error}>{error || helper}</Helper>
    </Box>
  );
}
