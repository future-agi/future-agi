import React from "react";
import PropTypes from "prop-types";
import { MenuItem, TextField } from "@mui/material";

const isNumericType = (type) => type === "integer" || type === "number";

// One static parameter of a code eval (a function_params_schema entry).
// Numbers are sent as numbers and booleans as real booleans, because the
// backend schema check rejects "42" for a boolean and text for a number.
const CodeParamField = ({ name, schema, value, helperText, onChange }) => {
  if (schema?.type === "boolean") {
    const selected = typeof value === "boolean" ? String(value) : "";
    return (
      <TextField
        select
        fullWidth
        size="small"
        label={name}
        value={selected}
        onChange={(e) => {
          const raw = e.target.value;
          onChange(name, raw === "" ? undefined : raw === "true");
        }}
        helperText={
          helperText ||
          (typeof schema?.default === "boolean"
            ? `Default: ${String(schema.default)}`
            : "")
        }
        sx={{ mb: 1 }}
      >
        <MenuItem value="">Default</MenuItem>
        <MenuItem value="true">true</MenuItem>
        <MenuItem value="false">false</MenuItem>
      </TextField>
    );
  }

  const numeric = isNumericType(schema?.type);
  return (
    <TextField
      fullWidth
      size="small"
      type={numeric ? "number" : "text"}
      label={name}
      value={value ?? ""}
      onChange={(e) => {
        const raw = e.target.value;
        let next = raw;
        if (numeric && raw !== "") {
          const n = Number(raw);
          if (!Number.isNaN(n)) next = n;
        }
        onChange(name, next);
      }}
      helperText={helperText || ""}
      placeholder={
        schema?.nullable ? "optional" : String(schema?.default ?? "")
      }
      sx={{ mb: 1 }}
    />
  );
};

CodeParamField.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  value: PropTypes.any,
  helperText: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

export default CodeParamField;
