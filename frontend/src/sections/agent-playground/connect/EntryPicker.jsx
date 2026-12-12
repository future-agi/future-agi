import PropTypes from "prop-types";
import { useId } from "react";
import { Autocomplete, Box, TextField, Typography } from "@mui/material";
import { ENTRY_REASON_LABELS } from "./entryFile";
import { MONO } from "./connectStyles";

const keepAll = (options) => options;

const labelOf = (option) =>
  typeof option === "string" ? option : option?.path || "";

/** The file the agent starts from: one the scan offered, or a path typed in. */
export default function EntryPicker({
  value,
  onChange,
  options = [],
  placeholder = "src/server.ts",
  helper = "The file that starts the agent. Pick one we found or type its path.",
  error = null,
  disabled = false,
}) {
  const inputId = useId();
  const captionId = `${inputId}-caption`;
  const caption = error || helper;
  return (
    <Box data-testid="entry-picker" sx={{ minWidth: 0 }}>
      <Typography
        component="label"
        htmlFor={inputId}
        sx={{ display: "block", typography: "s1", fontWeight: 500, mb: 0.5 }}
      >
        Entry file
      </Typography>
      <Autocomplete
        id={inputId}
        freeSolo
        size="small"
        disabled={disabled}
        options={options}
        filterOptions={keepAll}
        getOptionLabel={labelOf}
        isOptionEqualToValue={(option, picked) =>
          option.path === labelOf(picked)
        }
        value={value || null}
        inputValue={value}
        onInputChange={(_event, next) => onChange(next ?? "")}
        onChange={(_event, picked) => onChange(labelOf(picked))}
        renderOption={(props, option) => (
          <Box component="li" {...props} key={option.path} sx={{ gap: 1 }}>
            <Box
              component="span"
              sx={{ fontFamily: MONO, typography: "s1", flex: 1, minWidth: 0 }}
            >
              {option.path}
            </Box>
            <Box
              component="span"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {ENTRY_REASON_LABELS[option.reason] || ""}
            </Box>
          </Box>
        )}
        renderInput={(params) => (
          <TextField
            {...params}
            error={!!error}
            placeholder={placeholder}
            inputProps={{
              ...params.inputProps,
              "aria-describedby": captionId,
              spellCheck: false,
            }}
            sx={{
              "& .MuiInputBase-input": { typography: "s1", fontFamily: MONO },
            }}
          />
        )}
      />
      <Typography
        id={captionId}
        sx={{
          typography: "s3",
          color: error ? "status.danger.fg" : "text.subtitle",
          mt: 0.5,
        }}
      >
        {caption}
      </Typography>
    </Box>
  );
}

EntryPicker.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      path: PropTypes.string.isRequired,
      reason: PropTypes.string,
    }),
  ),
  placeholder: PropTypes.string,
  helper: PropTypes.node,
  error: PropTypes.node,
  disabled: PropTypes.bool,
};
