import PropTypes from "prop-types";
import {
  Box,
  Checkbox,
  Chip,
  FormControlLabel,
  InputAdornment,
  InputBase,
  MenuItem,
  OutlinedInput,
  Select,
  Stack,
  Typography,
} from "@mui/material";

import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";

import { formatCredits, formatMinutes } from "./fixRunView";
import { budgetSteps, marginSteps, minuteSteps } from "./launchFormView";

// The launch form's rows, shared by Run Epoch from a run and from an Error Feed
// issue: one label column, one value column, hairline between rows.

const selectSx = {
  height: 34,
  typography: "s2",
  "& .MuiSelect-select": { typography: "s2", py: 0.75 },
};

// `firstLine` keeps the label beside the first line of a value that wraps under a
// 34px control, instead of centred on the whole value. `even` gives every row the same
// space above and below its content, the first row and one-line rows included, with the
// label on the baseline of the value's first line.
export function Row({
  k,
  center = false,
  firstLine = false,
  even = false,
  children,
}) {
  const align = center && !firstLine ? "center" : "flex-start";
  return (
    <Stack
      direction="row"
      spacing={1.5}
      alignItems={even ? "baseline" : align}
      sx={{
        py: 1,
        minHeight: even ? 0 : 38,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0, pt: even ? 1 : 0 },
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.subtitle",
          width: 110,
          flexShrink: 0,
          ...(firstLine && { pt: 1 }),
        }}
      >
        {k}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
    </Stack>
  );
}
Row.propTypes = {
  k: PropTypes.string.isRequired,
  center: PropTypes.bool,
  firstLine: PropTypes.bool,
  even: PropTypes.bool,
  children: PropTypes.node,
};

// Values typed one at a time, each added by Enter, a comma or leaving the field.
// Values in `lockedValues` come from the agent's Constraints and stay non-removable.
export function ChipsInput({
  values,
  onChange,
  label,
  placeholder,
  testId,
  lockedValues = [],
}) {
  const lockedSet = new Set(lockedValues);
  const add = (input) => {
    const v = input.value.trim().replace(/,$/, "").trim();
    if (!v) return;
    onChange([...new Set([...values, v])]);
    input.value = "";
  };
  return (
    <Stack
      direction="row"
      flexWrap="wrap"
      alignItems="center"
      gap={0.75}
      data-testid={testId}
    >
      {values.map((p) => {
        const isLocked = lockedSet.has(p);
        if (isLocked) {
          return (
            <CustomTooltip
              key={p}
              title="Protected by this agent's Constraints"
              size="small"
              arrow
            >
              <Chip
                size="small"
                label={p}
                icon={
                  <Iconify
                    icon="solar:lock-keyhole-minimalistic-linear"
                    width={13}
                  />
                }
                data-testid={`locked-chip-${p}`}
              />
            </CustomTooltip>
          );
        }
        return (
          <Chip
            key={p}
            size="small"
            label={p}
            onDelete={() => onChange(values.filter((x) => x !== p))}
          />
        );
      })}
      <InputBase
        placeholder={
          values.length ? "Add another, then press Enter" : placeholder
        }
        inputProps={{ "aria-label": label }}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            add(e.target);
          }
        }}
        onChange={(e) => {
          if (e.target.value.endsWith(",")) add(e.target);
        }}
        onBlur={(e) => add(e.target)}
        sx={{
          flex: 1,
          minWidth: 180,
          "& .MuiInputBase-input": { typography: "s2", p: 0, height: 22 },
        }}
      />
    </Stack>
  );
}
ChipsInput.propTypes = {
  values: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  label: PropTypes.string.isRequired,
  placeholder: PropTypes.string.isRequired,
  testId: PropTypes.string,
  lockedValues: PropTypes.array,
};

// The parts of the agent an epoch may change; one the agent can't take says why.
export function SurfacesRow({ surfaces, value, onChange }) {
  return (
    <Row k="May change" center>
      <Stack direction="row" flexWrap="wrap" columnGap={2}>
        {surfaces.map((s) => (
          <CustomTooltip
            key={s.id}
            show={!s.allowed && !!s.reason}
            title={s.reason || ""}
            size="small"
            arrow
          >
            <Box component="span">
              <FormControlLabel
                label={s.label}
                disabled={!s.allowed}
                control={
                  <Checkbox
                    size="small"
                    checked={value.includes(s.id)}
                    onChange={() =>
                      onChange(
                        value.includes(s.id)
                          ? value.filter((x) => x !== s.id)
                          : [...value, s.id],
                      )
                    }
                  />
                }
                sx={{
                  mr: 0,
                  "& .MuiFormControlLabel-label": { typography: "s2" },
                }}
              />
            </Box>
          </CustomTooltip>
        ))}
      </Stack>
    </Row>
  );
}
SurfacesRow.propTypes = {
  surfaces: PropTypes.array.isRequired,
  value: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
};

// Without a time limit of its own, the platform sizes one from the suite at launch.
const SUITE_SIZED = "";

// Models, Reply time and Agent's cost: what the winner must keep. `modelsNote`
// replaces the model list when the agent's models can't be locked.
export function LaunchGuards({
  modelsNote,
  models,
  onModels,
  latencyMargin,
  onLatencyMargin,
  costMargin,
  onCostMargin,
  costLimit,
  onCostLimit,
}) {
  return (
    <>
      <Row k="Models" center>
        {modelsNote ? (
          <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
            {modelsNote}
          </Typography>
        ) : (
          <ChipsInput
            values={models}
            onChange={onModels}
            label="Add an allowed model"
            placeholder="The models it may call. Press Enter to add each."
            testId="allowed-models"
          />
        )}
      </Row>
      <Row k="Reply time" center>
        <Select
          size="small"
          value={latencyMargin}
          onChange={(e) => onLatencyMargin(Number(e.target.value))}
          sx={{ ...selectSx, width: 220 }}
          inputProps={{ "aria-label": "Reply time margin" }}
        >
          {marginSteps(latencyMargin).map((n) => (
            <MenuItem key={n} value={n} sx={{ typography: "s2" }}>
              {n === 0 ? "No increase" : `Up to ${n}% slower than now`}
            </MenuItem>
          ))}
        </Select>
      </Row>
      <Row k="Agent's cost" center firstLine>
        {/* One line where it fits; in a narrower form the limit moves under the
            margin as one phrase, never word by word. Both boxes share one height. */}
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          columnGap={1.5}
          rowGap={1}
        >
          <Select
            size="small"
            value={costMargin}
            onChange={(e) => onCostMargin(Number(e.target.value))}
            sx={{ ...selectSx, width: 220 }}
            inputProps={{ "aria-label": "Agent's cost margin" }}
          >
            {marginSteps(costMargin).map((n) => (
              <MenuItem key={n} value={n} sx={{ typography: "s2" }}>
                {n === 0 ? "No increase" : `Up to ${n}% more than now`}
              </MenuItem>
            ))}
          </Select>
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ whiteSpace: "nowrap" }}
            data-testid="agent-cost-limit"
          >
            <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
              and at most
            </Typography>
            <OutlinedInput
              size="small"
              value={costLimit}
              onChange={(e) => onCostLimit(e.target.value)}
              placeholder="No limit"
              startAdornment={
                <InputAdornment position="start">
                  <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
                    $
                  </Typography>
                </InputAdornment>
              }
              inputProps={{
                "aria-label": "Agent's cost limit per conversation",
                inputMode: "decimal",
              }}
              sx={{
                ...selectSx,
                width: 110,
                "& .MuiOutlinedInput-input": { typography: "s2", py: 0.75 },
              }}
            />
            <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
              per conversation
            </Typography>
          </Stack>
        </Stack>
      </Row>
    </>
  );
}

LaunchGuards.propTypes = {
  modelsNote: PropTypes.string,
  models: PropTypes.array.isRequired,
  onModels: PropTypes.func.isRequired,
  latencyMargin: PropTypes.number.isRequired,
  onLatencyMargin: PropTypes.func.isRequired,
  costMargin: PropTypes.number.isRequired,
  onCostMargin: PropTypes.func.isRequired,
  costLimit: PropTypes.string.isRequired,
  onCostLimit: PropTypes.func.isRequired,
};

// Budget and Stops at: what the whole epoch may spend. A null `minutes` leaves
// the time limit to the platform.
export function LaunchBudget({
  limits,
  budget,
  onBudget,
  minutes,
  onMinutes,
  minutesFromSuite = false,
}) {
  return (
    <>
      <Row k="Budget" center>
        <Stack direction="row" spacing={1.5}>
          <Select
            size="small"
            value={budget}
            onChange={(e) => onBudget(Number(e.target.value))}
            sx={{ ...selectSx, width: 220 }}
            inputProps={{ "aria-label": "Budget" }}
          >
            {budgetSteps(budget, limits).map((n) => (
              <MenuItem key={n} value={n} sx={{ typography: "s2" }}>
                {formatCredits(n)}
              </MenuItem>
            ))}
          </Select>
          <Select
            size="small"
            value={minutes ?? SUITE_SIZED}
            displayEmpty
            onChange={(e) =>
              onMinutes(
                e.target.value === SUITE_SIZED ? null : Number(e.target.value),
              )
            }
            sx={{ ...selectSx, width: 220 }}
            inputProps={{ "aria-label": "Time limit" }}
          >
            {minutesFromSuite ? (
              <MenuItem value={SUITE_SIZED} sx={{ typography: "s2" }}>
                Sized from the suite
              </MenuItem>
            ) : null}
            {minuteSteps(minutes, limits).map((n) => (
              <MenuItem key={n} value={n} sx={{ typography: "s2" }}>
                {formatMinutes(n)}
              </MenuItem>
            ))}
          </Select>
        </Stack>
      </Row>
      <Row k="Stops at">
        <Typography sx={{ typography: "s2" }}>
          {`${formatCredits(budget)} or ${
            minutes == null
              ? "a time limit sized from the suite"
              : formatMinutes(minutes)
          }, whichever comes first.`}
        </Typography>
      </Row>
    </>
  );
}

LaunchBudget.propTypes = {
  limits: PropTypes.object.isRequired,
  budget: PropTypes.number.isRequired,
  onBudget: PropTypes.func.isRequired,
  minutes: PropTypes.number,
  onMinutes: PropTypes.func.isRequired,
  minutesFromSuite: PropTypes.bool,
};

// Models, Reply time, Agent's cost, Budget and Stops at, in that order: the
// Error Feed issue's Run Epoch shows them all; the run's Run Epoch splits them.
export default function LaunchLimits(props) {
  return (
    <>
      <LaunchGuards {...props} />
      <LaunchBudget {...props} />
    </>
  );
}

LaunchLimits.propTypes = {
  limits: PropTypes.object.isRequired,
  modelsNote: PropTypes.string,
  models: PropTypes.array.isRequired,
  onModels: PropTypes.func.isRequired,
  latencyMargin: PropTypes.number.isRequired,
  onLatencyMargin: PropTypes.func.isRequired,
  costMargin: PropTypes.number.isRequired,
  onCostMargin: PropTypes.func.isRequired,
  costLimit: PropTypes.string.isRequired,
  onCostLimit: PropTypes.func.isRequired,
  budget: PropTypes.number.isRequired,
  onBudget: PropTypes.func.isRequired,
  minutes: PropTypes.number,
  onMinutes: PropTypes.func.isRequired,
  minutesFromSuite: PropTypes.bool,
};
