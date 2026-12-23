import type { ReactNode } from "react";
import { Box, Stack, TextField, Typography } from "@mui/material";
import {
  MAX_SCENARIOS,
  isValidScenarioCount,
} from "../../../panels/scenarioCountRules";
import {
  PARALLELISM_COPY,
  isParallelismOverLimit,
} from "../../../parallelism.constants";
import ParallelismLimitError from "../../../panels/ParallelismLimitError";
import { INPUT_SX, ROW_BOX_SX, T12 } from "../../drawerStyles";
import type { ParallelBuild } from "./panelBuild.types";

/** A count row: title and line on the left, a small number box on the right. */
export function NumberRow({
  title,
  line,
  error,
  value,
  onChange,
  ariaLabel,
  disabled,
}: {
  title: string;
  line?: ReactNode;
  error?: ReactNode;
  value?: string;
  onChange: (value: string) => void;
  ariaLabel?: string;
  disabled?: boolean;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ ...ROW_BOX_SX, px: 1.5, py: 1 }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{title}</Typography>
        <Typography
          sx={{ ...T12, color: error ? "error.main" : "text.secondary" }}
        >
          {error || line}
        </Typography>
      </Box>
      <TextField
        size="small"
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        error={!!error}
        inputProps={{ inputMode: "numeric", "aria-label": ariaLabel || title }}
        sx={{
          ...INPUT_SX,
          width: 96,
          flexShrink: 0,
          "& .MuiInputBase-root": { minHeight: 32 },
        }}
      />
    </Stack>
  );
}

/** How many scenarios the build generates, 1 to 1,000. Digits only. */
export function ScenarioRow({
  value,
  onChange,
}: {
  value?: string;
  onChange: (value: string) => void;
}) {
  const n = Number(value) || 0;
  const ok = isValidScenarioCount(value);
  const onInput = (raw: string) => {
    const digits = raw.replace(/\D/g, "").replace(/^0+/, "").slice(0, 4);
    onChange(
      digits && Number(digits) > MAX_SCENARIOS ? String(MAX_SCENARIOS) : digits,
    );
  };
  return (
    <NumberRow
      title="Scenarios to generate"
      line={`We'll generate ${n.toLocaleString()} scenario${n === 1 ? "" : "s"} when it builds. Set any number up to ${MAX_SCENARIOS.toLocaleString()}.`}
      error={ok ? null : `Between 1 and ${MAX_SCENARIOS.toLocaleString()}.`}
      value={value}
      onChange={onInput}
    />
  );
}

/** How many scenarios run at once in one sandbox (the build's parallelism). */
export function ParallelRow({ build }: { build: ParallelBuild }) {
  const {
    parallelismEnabled: enabled,
    parallelism,
    parallelismInput,
    admittedParallelism,
  } = build;
  // null until preflight answers: editable, with a hint that preflight checks it.
  const on = enabled !== false;
  // The notes the old Build tab showed: what a typed-over-the-limit value becomes, and
  // what preflight admits once it has run.
  const notes = [
    on &&
      !isParallelismOverLimit(parallelismInput) &&
      String(parallelismInput ?? "") !== String(parallelism) &&
      `Will use ${parallelism}.`,
    on &&
      typeof admittedParallelism === "number" &&
      PARALLELISM_COPY.admitted(admittedParallelism, parallelism),
  ].filter((note): note is string => Boolean(note));
  return (
    <NumberRow
      title={PARALLELISM_COPY.label}
      error={
        on && isParallelismOverLimit(parallelismInput) ? (
          <ParallelismLimitError />
        ) : null
      }
      line={
        <>
          {PARALLELISM_COPY.hint(enabled)}
          {notes.map((n) => (
            <Box
              key={n}
              component="span"
              sx={{ display: "block", color: "text.primary" }}
            >
              {n}
            </Box>
          ))}
        </>
      }
      value={on ? parallelismInput : "1"}
      onChange={build.setParallelism}
      disabled={!on}
    />
  );
}
