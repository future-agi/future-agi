// `variable-ref`: a reference to an upstream value, picked from the node's
// connected outputs or typed freely.
import React, { useMemo } from "react";
import { Autocomplete, TextField } from "@mui/material";
import useConnectedNodeVariables from "../../hooks/useConnectedNodeVariables";
import { widgetPropTypes } from "./builtins";

const TEMPLATE_RE = /^\{\{\s*([\s\S]*?)\s*\}\}$/;

/** The bare reference (`Node.output`) of a stored value. */
export const bareRef = (value) => {
  if (typeof value !== "string") return "";
  const match = value.match(TEMPLATE_RE);
  return match ? match[1] : value;
};

/**
 * `ui:options.format`: "path" (default) stores `Node.output`; "template"
 * stores `{{Node.output}}`. The field always shows the bare reference.
 */
export function VariableRefWidget({
  value,
  onChange,
  options,
  nodeId,
  disabled,
  error,
  label,
  help,
  placeholder,
  required,
  path,
}) {
  const asTemplate = options?.format === "template";
  const { dropdownOptions } = useConnectedNodeVariables(nodeId);
  const choices = useMemo(
    () => (dropdownOptions || []).map((o) => o.value),
    [dropdownOptions],
  );
  const shown = bareRef(value);
  const commit = (next) => {
    const text = next ?? "";
    onChange(asTemplate && text ? `{{${text}}}` : text);
  };

  return (
    <Autocomplete
      freeSolo
      size="small"
      fullWidth
      options={choices}
      value={shown}
      inputValue={shown}
      disabled={disabled}
      onChange={(_e, next) => commit(next)}
      onInputChange={(_e, next, reason) => {
        if (reason !== "reset") commit(next);
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          required={required}
          placeholder={placeholder || "Node.output"}
          error={!!error}
          helperText={error || help || undefined}
          inputProps={{ ...params.inputProps, "data-field-path": path }}
        />
      )}
    />
  );
}
VariableRefWidget.propTypes = widgetPropTypes;
