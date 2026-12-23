// Built-in leaf widgets on design-system inputs. Every widget takes
// { value, onChange, schema, options, path, nodeId, disabled, error, label,
//   help, placeholder, required } and renders server text as text only.
import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  FormControlLabel,
  FormHelperText,
  MenuItem,
  Stack,
  Switch,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";

export const widgetPropTypes = {
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  schema: PropTypes.object,
  options: PropTypes.object,
  path: PropTypes.string,
  nodeId: PropTypes.string,
  disabled: PropTypes.bool,
  error: PropTypes.string,
  label: PropTypes.string,
  help: PropTypes.string,
  placeholder: PropTypes.string,
  required: PropTypes.bool,
};

const helperOf = (error, help) => error || help || undefined;

export function TextWidget({
  value,
  onChange,
  disabled,
  error,
  label,
  help,
  placeholder,
  required,
  path,
}) {
  return (
    <TextField
      size="small"
      fullWidth
      label={label}
      required={required}
      placeholder={placeholder}
      value={value ?? ""}
      disabled={disabled}
      error={!!error}
      helperText={helperOf(error, help)}
      onChange={(e) => onChange(e.target.value)}
      inputProps={{ "data-field-path": path }}
    />
  );
}
TextWidget.propTypes = widgetPropTypes;

export function TextareaWidget(props) {
  const { value, onChange, disabled, error, label, help, placeholder } = props;
  return (
    <TextField
      size="small"
      fullWidth
      multiline
      minRows={3}
      maxRows={12}
      label={label}
      required={props.required}
      placeholder={placeholder}
      value={value ?? ""}
      disabled={disabled}
      error={!!error}
      helperText={helperOf(error, help)}
      onChange={(e) => onChange(e.target.value)}
      inputProps={{ "data-field-path": props.path }}
    />
  );
}
TextareaWidget.propTypes = widgetPropTypes;

export function NumberWidget({
  value,
  onChange,
  schema,
  disabled,
  error,
  label,
  help,
  placeholder,
  required,
  path,
}) {
  const [textValue, setTextValue] = useState(
    value === null || value === undefined ? "" : String(value),
  );
  useEffect(() => {
    setTextValue((prev) =>
      Number(prev) === value && prev !== ""
        ? prev
        : value === null || value === undefined
          ? ""
          : String(value),
    );
  }, [value]);
  const isInteger = schema?.type === "integer";
  return (
    <TextField
      size="small"
      fullWidth
      type="number"
      label={label}
      required={required}
      placeholder={placeholder}
      value={textValue}
      disabled={disabled}
      error={!!error}
      helperText={helperOf(error, help)}
      inputProps={{
        "data-field-path": path,
        ...(typeof schema?.minimum === "number" && { min: schema.minimum }),
        ...(typeof schema?.maximum === "number" && { max: schema.maximum }),
        step: isInteger ? 1 : "any",
      }}
      onChange={(e) => {
        const raw = e.target.value;
        setTextValue(raw);
        if (raw.trim() === "") onChange(null);
        else {
          const n = Number(raw);
          if (Number.isFinite(n)) onChange(isInteger ? Math.trunc(n) : n);
        }
      }}
    />
  );
}
NumberWidget.propTypes = widgetPropTypes;

export function SwitchWidget({
  value,
  onChange,
  disabled,
  error,
  label,
  help,
}) {
  return (
    <Stack>
      <FormControlLabel
        control={
          <Switch
            size="small"
            checked={value === true}
            disabled={disabled}
            onChange={(e) => onChange(e.target.checked)}
          />
        }
        label={<Typography typography="s1">{label}</Typography>}
      />
      {(error || help) && (
        <FormHelperText error={!!error}>{helperOf(error, help)}</FormHelperText>
      )}
    </Stack>
  );
}
SwitchWidget.propTypes = widgetPropTypes;

/** Options of an enum: values with `enumNames` labels (plain text). */
const enumOptions = (schema) => {
  const values = Array.isArray(schema?.enum) ? schema.enum : [];
  const names = Array.isArray(schema?.enumNames) ? schema.enumNames : [];
  return values.map((v, i) => ({
    value: v,
    label:
      typeof names[i] === "string" && names[i]
        ? names[i]
        : v === null
          ? "None"
          : String(v),
  }));
};

export function SelectWidget({
  value,
  onChange,
  schema,
  disabled,
  error,
  label,
  help,
  required,
  path,
}) {
  const options = enumOptions(schema);
  const index = options.findIndex((o) => o.value === value);
  return (
    <TextField
      select
      size="small"
      fullWidth
      label={label}
      required={required}
      value={index === -1 ? "" : String(index)}
      disabled={disabled}
      error={!!error}
      helperText={helperOf(error, help)}
      inputProps={{ "data-field-path": path }}
      onChange={(e) => onChange(options[Number(e.target.value)]?.value)}
    >
      {options.map((o, i) => (
        <MenuItem key={String(i)} value={String(i)}>
          {o.label}
        </MenuItem>
      ))}
    </TextField>
  );
}
SelectWidget.propTypes = widgetPropTypes;

export function SegmentedWidget({
  value,
  onChange,
  schema,
  disabled,
  error,
  label,
  help,
}) {
  const options = enumOptions(schema);
  const index = options.findIndex((o) => o.value === value);
  return (
    <Stack spacing={0.5}>
      {label && (
        <Typography typography="s1" color="text.primary">
          {label}
        </Typography>
      )}
      <ToggleButtonGroup
        exclusive
        size="small"
        value={index === -1 ? null : String(index)}
        disabled={disabled}
        aria-label={label}
        onChange={(_e, next) => {
          if (next !== null) onChange(options[Number(next)]?.value);
        }}
      >
        {options.map((o, i) => (
          <ToggleButton key={String(i)} value={String(i)}>
            {o.label}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      {(error || help) && (
        <FormHelperText error={!!error}>{helperOf(error, help)}</FormHelperText>
      )}
    </Stack>
  );
}
SegmentedWidget.propTypes = widgetPropTypes;

const toJsonText = (value) => {
  if (value === undefined) return "";
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "";
  }
};

/** JSON editor for values without a usable schema; commits on blur. */
export function JsonWidget({
  value,
  onChange,
  disabled,
  error,
  label,
  help,
  path,
}) {
  const [draft, setDraft] = useState(() => toJsonText(value));
  const [parseError, setParseError] = useState(null);
  useEffect(() => {
    setDraft(toJsonText(value));
    setParseError(null);
  }, [value]);
  const commit = () => {
    if (draft.trim() === "") {
      setParseError(null);
      onChange(null);
      return;
    }
    try {
      onChange(JSON.parse(draft));
      setParseError(null);
    } catch {
      setParseError("Not valid JSON");
    }
  };
  return (
    <TextField
      size="small"
      fullWidth
      multiline
      minRows={3}
      maxRows={16}
      label={label}
      value={draft}
      disabled={disabled}
      error={!!(parseError || error)}
      helperText={helperOf(parseError || error, help)}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      inputProps={{
        "data-field-path": path,
        style: { fontFamily: "monospace" },
      }}
    />
  );
}
JsonWidget.propTypes = widgetPropTypes;
