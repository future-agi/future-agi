import PropTypes from "prop-types";
import { Stack, TextField, Typography } from "@mui/material";
import {
  MAX_PARALLELISM,
  PARALLELISM_COPY,
  isParallelismOverLimit,
} from "../parallelism.constants";
import ParallelismLimitError from "./ParallelismLimitError";

export default function ParallelismField({
  value,
  input,
  onChange,
  enabled = true,
  admitted,
}) {
  // null until preflight answers: editable, with a hint that preflight checks it.
  const on = enabled !== false;
  const shown = on ? value : 1;
  const overLimit = on && isParallelismOverLimit(input);
  return (
    <Stack spacing={0.5}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={1.5}
        alignItems={{ sm: "center" }}
      >
        <TextField
          size="small"
          type="number"
          label={PARALLELISM_COPY.label}
          value={on ? input ?? String(value) : 1}
          onChange={(event) => onChange(event.target.value)}
          disabled={!on}
          inputProps={{ min: 1, max: MAX_PARALLELISM }}
          error={overLimit}
          helperText={
            overLimit ? (
              <ParallelismLimitError />
            ) : on && String(input ?? "") !== String(value) ? (
              `Will use ${value}`
            ) : undefined
          }
          sx={{
            width: 140,
            flexShrink: 0,
            "& .MuiFormHelperText-root": {
              width: "max-content",
              maxWidth: 360,
            },
          }}
        />
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {PARALLELISM_COPY.hint(enabled)}
        </Typography>
      </Stack>
      {on && typeof admitted === "number" && (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {PARALLELISM_COPY.admitted(admitted, shown)}
        </Typography>
      )}
    </Stack>
  );
}

ParallelismField.propTypes = {
  value: PropTypes.number,
  input: PropTypes.string,
  onChange: PropTypes.func,
  enabled: PropTypes.bool,
  admitted: PropTypes.number,
};
