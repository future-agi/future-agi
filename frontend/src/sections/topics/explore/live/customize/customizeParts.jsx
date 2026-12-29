import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, TextField, Tooltip, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";

// Small pieces the Customize drawers share: an ⓘ that holds a line of help,
// a row of daily bars, labelled count bars, and the field for what the
// project's agent does.

// As much as the server keeps.
const DESCRIPTION_MAX = 500;

/** What the agent does, in the project's own words: the model is told it
    with everything it reads (Basic reads with no model, so has no use for
    it). */
export function AgentDescription({ value, onChange, one }) {
  return (
    <TextField
      size="small"
      multiline
      minRows={2}
      maxRows={6}
      fullWidth
      label="What your agent does (optional)"
      placeholder="Helps shoppers track an order, return an item or change an address."
      value={value}
      onChange={(event) => onChange(event.target.value)}
      InputLabelProps={{ shrink: true }}
      inputProps={{ maxLength: DESCRIPTION_MAX }}
      helperText={`The model reads this with each ${one}, so it can tell what the agent should have done.`}
    />
  );
}
AgentDescription.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  one: PropTypes.string.isRequired,
};

/** An ⓘ whose tooltip holds the help for the label beside it. */
export function InfoTip({ title, label = "More about this" }) {
  return (
    <Tooltip title={title} arrow>
      <Box
        component="span"
        tabIndex={0}
        role="img"
        aria-label={`${label}: ${title}`}
        sx={{ display: "inline-flex", color: "text.tertiary" }}
      >
        <Iconify icon="solar:info-circle-linear" width={13} />
      </Box>
    </Tooltip>
  );
}
InfoTip.propTypes = {
  title: PropTypes.string.isRequired,
  label: PropTypes.string,
};

/** One bar a day, scaled to the highest day; `label` reads them out. */
export function DailyBars({ values, label, height = 36, highlightFrom }) {
  const max = Math.max(1, ...values.map((v) => v ?? 0));
  return (
    <Box
      role="img"
      aria-label={label}
      sx={{
        display: "flex",
        alignItems: "flex-end",
        gap: "3px",
        height,
        minWidth: 0,
      }}
    >
      {values.map((value, i) => (
        <Box
          key={i}
          sx={{
            flex: 1,
            minWidth: 2,
            height: `${Math.max(4, (100 * (value ?? 0)) / max)}%`,
            borderRadius: "2px",
            bgcolor: (theme) =>
              Number.isFinite(highlightFrom) && i < highlightFrom
                ? alpha(seriesColor(theme, 0), 0.3)
                : seriesColor(theme, 0),
          }}
        />
      ))}
    </Box>
  );
}
DailyBars.propTypes = {
  values: PropTypes.arrayOf(PropTypes.number).isRequired,
  label: PropTypes.string.isRequired,
  height: PropTypes.number,
  // Days before this index draw lighter (before something first showed).
  highlightFrom: PropTypes.number,
};

/** A name, a bar for its count and the count, one line per item. */
export function CountBars({
  items,
  labelWidth = 170,
  valueWidth = 56,
  format = formatCount,
}) {
  const max = Math.max(1, ...items.map((item) => item.value ?? 0));
  return (
    <Stack gap={0.75}>
      {items.map((item) => (
        <Box
          key={item.key ?? item.label}
          sx={{
            display: "grid",
            gridTemplateColumns: `${labelWidth}px minmax(0,1fr) ${valueWidth}px`,
            alignItems: "center",
            gap: 1,
          }}
        >
          <Typography variant="s1" noWrap title={item.label}>
            {item.label}
          </Typography>
          <Box
            sx={{
              height: 10,
              borderRadius: "3px",
              width: `${Math.max(2, (100 * (item.value ?? 0)) / max)}%`,
              bgcolor: (theme) => seriesColor(theme, 0),
            }}
          />
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}
          >
            {format(item.value ?? 0)}
          </Typography>
        </Box>
      ))}
    </Stack>
  );
}
CountBars.propTypes = {
  // How a bar's number is said.
  format: PropTypes.func,
  valueWidth: PropTypes.number,
  items: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string,
      label: PropTypes.string.isRequired,
      value: PropTypes.number,
    }),
  ).isRequired,
  labelWidth: PropTypes.number,
};

/** A step's heading: a number in a circle, the step's name and its help. */
export function StepHeading({ n, title, help, done = false, children }) {
  return (
    <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1.25 }}>
      {(n != null || done) && (
        <Box
          aria-hidden="true"
          sx={{
            width: 20,
            height: 20,
            borderRadius: "50%",
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            typography: "s3",
            fontWeight: 600,
            border: 1,
            borderColor: done ? "transparent" : "divider",
            bgcolor: done ? "action.selected" : "transparent",
            color: "text.secondary",
          }}
        >
          {done ? <Iconify icon="solar:check-read-linear" width={11} /> : n}
        </Box>
      )}
      <Typography variant="m3" component="h3" sx={{ fontWeight: 600 }}>
        {title}
      </Typography>
      {help && <InfoTip title={help} label={title} />}
      <Box sx={{ flex: 1 }} />
      {children}
    </Stack>
  );
}
StepHeading.propTypes = {
  n: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  title: PropTypes.string.isRequired,
  help: PropTypes.string,
  done: PropTypes.bool,
  children: PropTypes.node,
};
