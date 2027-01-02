import React from "react";
import PropTypes from "prop-types";
import { Controller } from "react-hook-form";
import { TextField } from "@mui/material";
import { SpinnerControls } from "src/components/SpinnerControls/SpinnerControls";
import { handleNumericInput } from "../ComplexFilter/numeric-input";

/**
 * A wrapper component for displaying MUI TextField with react-hook-form
 */
const FormTextFieldV2 = React.forwardRef(
  (
    {
      control,
      fieldName,
      helperText,
      sx = {},
      label,
      defaultValue,
      onBlur,
      onChange: propOnChange,
      fieldType = "text",
      // A number field keeps one leading "-" only when this is set. Taken out
      // of ``rest`` so it never reaches MUI or the DOM.
      allowNegative = false,
      // Filter ``shrink`` out of ``rest`` — it belongs only on InputLabel.
      // See note in rhf-text-field.jsx for why.
      // eslint-disable-next-line no-unused-vars
      shrink: _shrink,
      ...rest
    },
    ref,
  ) => {
    const isNumber = fieldType === "number";

    const updateValue = (onChange, nextValue, event) => {
      // Paired fields can read the updated form value during validation.
      onChange(nextValue);
      propOnChange?.(event);
    };

    const handleStep = (onChange, value, nextValue) => {
      if (value != null && value !== "" && Number(value) === nextValue) return;

      // The spinner supplies a number, but input change handlers read a string.
      const target = {
        name: rest.inputProps?.name ?? rest.name ?? fieldName,
        type: "number",
        value: String(nextValue),
        valueAsNumber: nextValue,
      };
      updateValue(onChange, nextValue, {
        type: "change",
        target,
        currentTarget: target,
      });
    };

    return (
      <Controller
        rules={{ required: rest.required }}
        render={({
          field: { onChange, value, onBlur: defaultBlur, ref: rhfRef },
          formState: { errors },
        }) => (
          <TextField
            type={fieldType}
            label={!rest.hiddenLabel ? label : null}
            onChange={(e) => {
              const newValue =
                fieldType === "number"
                  ? handleNumericInput(e.target.value, { allowNegative })
                  : e.target.value;
              const parsedValue =
                isNumber && newValue !== "" ? parseFloat(newValue) : newValue;
              // "-" or "-." alone is half a number: the form gets "", as a
              // number input reports it, never NaN.
              updateValue(
                onChange,
                allowNegative && Number.isNaN(parsedValue) ? "" : parsedValue,
                e,
              );
            }}
            onBlur={() => {
              defaultBlur();
              onBlur?.();
            }}
            inputRef={(el) => {
              rhfRef(el);
              if (ref) {
                ref.current = el;
              }
            }}
            value={value ?? ""}
            error={
              !!fieldName.split(".").reduce((obj, key) => obj?.[key], errors)
                ?.message || rest?.error
            }
            helperText={
              fieldName.split(".").reduce((obj, key) => obj?.[key], errors)
                ?.message || helperText
            }
            sx={{
              "& .MuiOutlinedInput-notchedOutline legend": {
                width:
                  (label?.length || 0) > 7
                    ? `${(label?.length || 0) - 1}ch`
                    : `${label?.length || 0}ch`,
              },
              "& .MuiFormHelperText-root": {
                marginLeft: 0,
              },
              ...sx,
              ...(fieldType === "date" && {
                "& input::-webkit-calendar-picker-indicator": {
                  display: "none",
                },
                "& input::-webkit-clear-button": {
                  display: "none",
                },
              }),
            }}
            inputProps={{
              ...(isNumber
                ? {
                    style: {
                      textAlign: "left",
                      paddingRight: "40px",
                    },
                  }
                : {}),
              ...rest.inputProps,
            }}
            InputProps={{
              endAdornment: isNumber ? (
                <div
                  role="presentation"
                  style={{ display: "contents" }}
                  onMouseDown={(event) => event.preventDefault()}
                >
                  <SpinnerControls
                    value={value ?? ""}
                    onChange={(nextValue) =>
                      handleStep(onChange, value, nextValue)
                    }
                  />
                </div>
              ) : (
                rest.InputProps?.endAdornment
              ),
              ...rest.InputProps,
              sx: {
                ...(rest.InputProps?.sx || {}),
                "& input:-webkit-autofill, & input:-webkit-autofill:hover, & input:-webkit-autofill:focus":
                  {
                    WebkitBoxShadow:
                      "0 0 0 1000px var(--bg-paper) inset !important",
                    WebkitTextFillColor: "var(--text-primary) !important",
                    backgroundColor: "transparent !important",
                  },
              },
            }}
            {...rest}
            // Merged, not replaced: a caller that sets only `shrink` keeps the
            // label's paper background. No left padding, so the label starts
            // where the field and the section text above it start.
            InputLabelProps={{
              shrink: true,
              ...rest.InputLabelProps,
              style: {
                display: "flex",
                paddingLeft: 0,
                paddingRight: 2,
                flexDirection: "row",
                alignItems: "center",
                background: "var(--bg-paper)",
                ...rest.InputLabelProps?.style,
              },
            }}
          />
        )}
        control={control}
        name={fieldName}
        defaultValue={defaultValue}
      />
    );
  },
);

FormTextFieldV2.displayName = "FormTextFieldV2";

export default FormTextFieldV2;

FormTextFieldV2.propTypes = {
  control: PropTypes.any,
  fieldName: PropTypes.string.isRequired,
  helperText: PropTypes.any,
  label: PropTypes.string || PropTypes.element,
  sx: PropTypes.object,
  defaultValue: PropTypes.any,
  onBlur: PropTypes.func,
  fieldType: PropTypes.string,
  allowNegative: PropTypes.bool,
  onChange: PropTypes.func,
  ref: PropTypes.object,
  shrink: PropTypes.bool,
};
