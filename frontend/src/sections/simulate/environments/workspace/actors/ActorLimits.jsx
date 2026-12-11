import PropTypes from "prop-types";
import { useId, useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Collapse,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { refusalText } from "../evals/refusalText";
import { ACTORS_COPY } from "./actors.constants";
import { words } from "./actorUtils";

const L = ACTORS_COPY.limits;

// "" is the channel's default, "none" is no limit.
const shown = (limits, key) => {
  if (!(key in limits)) return "";
  return limits[key] === null ? L.none : String(limits[key]);
};

// Non-numbers go as typed so the server's refusal names what is wrong.
const asLimit = (typed) => {
  if (typed.toLowerCase() === L.none) return null;
  const number = Number(typed);
  return Number.isFinite(number) ? number : typed;
};

const INPUT_WIDTH = 200;

// One setting as a key-value row: what it limits on the left, its input on the right.
// A select is a div, which a <label> can't name, so it points at the label's id instead.
function LimitRow({ id, label, help, labelsSelect = false, children }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: `minmax(0, 1fr) ${INPUT_WIDTH}px`,
        // The label's first line sits on the input's text line, whatever the
        // input's height, with help under the label or an error under the input.
        alignItems: "baseline",
        columnGap: 2,
        px: 1.5,
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        <Typography
          id={`${id}-label`}
          component={labelsSelect ? "div" : "label"}
          htmlFor={labelsSelect ? undefined : id}
          sx={{ display: "block", typography: "s1", color: "text.primary" }}
        >
          {label}
        </Typography>
        {help && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {help}
          </Typography>
        )}
      </Box>
      {children}
    </Box>
  );
}

LimitRow.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  help: PropTypes.string,
  labelsSelect: PropTypes.bool,
  children: PropTypes.node,
};

export default function ActorLimits({
  limits,
  fields: limitFields,
  models,
  locked,
  busy,
  error,
  onSave,
  defaultOpen = false,
}) {
  const baseId = useId();
  const [open, setOpen] = useState(defaultOpen);
  const [fields, setFields] = useState({});
  const numbers = limitFields.filter((one) => one.kind !== "model");
  const hasModel = limitFields.some((one) => one.kind === "model");
  const value = (key) =>
    key in fields
      ? fields[key]
      : key === "model"
        ? limits.model ?? ""
        : shown(limits, key);
  const put = (key) => (event) =>
    setFields((current) => ({ ...current, [key]: event.target.value }));
  const parsed = {};
  for (const { key } of numbers) {
    const typed = String(value(key)).trim();
    if (typed !== "") parsed[key] = asLimit(typed);
  }
  if (value("model")) parsed.model = value("model");
  const changed = Object.keys(fields).length > 0;
  const problems = error?.error === "limits_invalid" ? error.problems : [];
  const problemOf = (key) =>
    problems
      .filter((one) => one.field === key)
      .map((one) => one.message)
      .join(" ");
  const keys = new Set(limitFields.map((one) => one.key));
  const unplaced = problems.filter((one) => !keys.has(one.field));
  const stored = limitFields.filter(({ key }) =>
    key === "model" ? Boolean(limits.model) : key in limits,
  ).length;
  const idOf = (key) => `${baseId}-${key}`;
  const showModel = hasModel && models.length > 0;

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      <ButtonBase
        onClick={() => setOpen((current) => !current)}
        aria-expanded={open}
        aria-label={L.title}
        sx={{
          width: "100%",
          justifyContent: "flex-start",
          alignItems: "center",
          gap: 1,
          px: 1.5,
          py: 0.75,
          minHeight: 36,
          textAlign: "left",
          "&:hover, &.Mui-focusVisible": { bgcolor: "action.hover" },
        }}
      >
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={16}
          sx={{
            flexShrink: 0,
            color: "text.tertiary",
            transition: "transform .15s ease",
            transform: open ? "rotate(90deg)" : "none",
          }}
        />
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Typography
            component="div"
            sx={{ typography: "s1_2", fontWeight: "fontWeightMedium" }}
          >
            {L.title}
          </Typography>
          <Typography
            component="div"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {L.subtitle}
          </Typography>
        </Box>
        <Typography
          component="span"
          sx={{
            flexShrink: 0,
            typography: "s3",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {L.summary(stored)}
        </Typography>
      </ButtonBase>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
          {numbers.map(({ key, kind, default_label: defaultLabel }) => (
            <LimitRow
              key={key}
              id={idOf(key)}
              label={L.labels[key] || words(key)}
            >
              <TextField
                id={idOf(key)}
                size="small"
                fullWidth
                value={value(key)}
                onChange={put(key)}
                disabled={locked}
                placeholder={defaultLabel || L.channelDefault}
                error={Boolean(problemOf(key))}
                helperText={problemOf(key) || undefined}
                inputProps={{
                  inputMode: kind === "whole" ? "numeric" : "decimal",
                }}
              />
            </LimitRow>
          ))}
          {showModel && (
            <LimitRow
              id={idOf("model")}
              label={L.model}
              help={L.modelHelp}
              labelsSelect
            >
              <TextField
                id={idOf("model")}
                select
                size="small"
                fullWidth
                value={value("model")}
                onChange={put("model")}
                disabled={locked}
                SelectProps={{
                  displayEmpty: true,
                  SelectDisplayProps: {
                    "aria-labelledby": `${idOf("model")}-label`,
                  },
                }}
                error={Boolean(problemOf("model"))}
                helperText={problemOf("model") || undefined}
              >
                <MenuItem value="">{L.callerModel}</MenuItem>
                {models.map((one) => (
                  <MenuItem key={one} value={one}>
                    {one}
                  </MenuItem>
                ))}
              </TextField>
            </LimitRow>
          )}
          {(error && problems.length === 0) || unplaced.length > 0 ? (
            <Box
              sx={{
                px: 1.5,
                py: 1,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Alert severity="error">
                {unplaced.length > 0
                  ? unplaced.map((one) => one.message).join(" ")
                  : refusalText(error, L.saveFailed)}
              </Alert>
            </Box>
          ) : null}
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={2}
            sx={{ px: 1.5, py: 1 }}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {L.scenarioOverride}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              sx={{ flexShrink: 0 }}
              disabled={locked || busy || !changed}
              onClick={() => onSave(parsed, () => setFields({}))}
            >
              {L.save}
            </Button>
          </Stack>
        </Box>
      </Collapse>
    </Box>
  );
}

ActorLimits.propTypes = {
  // Null is no limit; a missing one takes the channel's default.
  limits: PropTypes.object.isRequired,
  fields: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      kind: PropTypes.oneOf(["whole", "seconds", "model"]).isRequired,
      default_label: PropTypes.string,
    }),
  ).isRequired,
  models: PropTypes.arrayOf(PropTypes.string),
  locked: PropTypes.bool,
  busy: PropTypes.bool,
  error: PropTypes.object,
  onSave: PropTypes.func.isRequired,
  // Tests and stories open it straight away; the Actors tab starts it closed.
  defaultOpen: PropTypes.bool,
};
