import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import { formatWhen } from "src/sections/projects/Insights/insightsFormat";
import { isRunActive } from "src/sections/projects/Insights/insightsLenses";
import { StackedBar } from "src/sections/projects/Insights/parts";

import { RUN_TEMPLATES, railSegments } from "./runInsightsModel";

/*
  The run's report rail: this run's saved reports, each with its share bar,
  and the run's four templates. Observe's rail lists five lenses over traces,
  sessions and users, and reruns a report over a time window; a run report
  has four templates over every finished trial of one run.
*/
const focusRing = {
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};

function RunReportCard({ config, selected, onOpen }) {
  const theme = useTheme();
  const latest = config.latest_run;
  const bar = railSegments(config, theme.palette.mode);
  const trialCount = latest?.sample_size ?? latest?.population_size;
  const line = [
    Number.isFinite(trialCount)
      ? `${trialCount} ${trialCount === 1 ? "trial" : "trials"}`
      : null,
    isRunActive(latest?.status)
      ? "Reading…"
      : formatWhen(latest?.created_at || config.created_at),
  ]
    .filter(Boolean)
    .join(" · ");
  const fill = selected ? "action.selected" : "transparent";
  return (
    <ButtonBase
      onClick={() => onOpen(config.id)}
      aria-current={selected ? "true" : undefined}
      sx={{
        display: "block",
        width: "100%",
        textAlign: "left",
        px: 1,
        py: 0.75,
        borderRadius: "6px",
        bgcolor: fill,
        "&:hover": { bgcolor: selected ? fill : "action.hover" },
        ...focusRing,
      }}
    >
      <Typography
        noWrap
        title={config.name || config.question}
        sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
      >
        {config.name || config.question}
      </Typography>
      <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
        {line}
      </Typography>
      {bar.length > 0 && (
        <Box sx={{ mt: 0.75 }}>
          <StackedBar segments={bar} height={4} />
        </Box>
      )}
    </ButtonBase>
  );
}
RunReportCard.propTypes = {
  config: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

export default function RunReportRail({ reports, selectedId, onOpen, onNew }) {
  return (
    <Box
      component="nav"
      aria-label="Run reports"
      sx={{
        borderRight: { md: "1px solid" },
        borderColor: { md: "divider" },
        pr: { md: 1.5 },
        minHeight: { md: "calc(100vh - 142px)" },
      }}
    >
      <Stack direction="row" alignItems="center">
        <Typography
          component="h2"
          sx={{ typography: "m3", fontWeight: 500, flex: 1 }}
        >
          Insights
        </Typography>
        <Button
          variant="outlined"
          size="small"
          color="inherit"
          startIcon={<Iconify icon="solar:add-linear" width={13} />}
          onClick={() => onNew("failures")}
        >
          New report
        </Button>
      </Stack>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1.5 }}>
        Find where the agent fails in this run, with the trials behind every
        number.
      </Typography>

      <Stack spacing={0.25}>
        {reports.map((config) => (
          <RunReportCard
            key={config.id}
            config={config}
            selected={config.id === selectedId}
            onOpen={onOpen}
          />
        ))}
      </Stack>

      <Typography
        component="h3"
        sx={{
          typography: "s3",
          fontWeight: 500,
          color: "text.tertiary",
          mt: reports.length ? 2 : 0,
          mb: 0.5,
        }}
      >
        Start from a template
      </Typography>
      {RUN_TEMPLATES.map((template) => (
        <ButtonBase
          key={template.id}
          onClick={() => onNew(template.id)}
          sx={{
            width: "100%",
            justifyContent: "flex-start",
            gap: 1,
            px: 1,
            minHeight: 28,
            borderRadius: "6px",
            "&:hover": { bgcolor: "action.hover" },
            ...focusRing,
          }}
        >
          <Iconify
            icon={template.icon}
            width={13}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
          <Typography noWrap sx={{ typography: "s1", color: "text.secondary" }}>
            {template.title}
          </Typography>
        </ButtonBase>
      ))}
    </Box>
  );
}

RunReportRail.propTypes = {
  reports: PropTypes.array.isRequired,
  selectedId: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  // Opens the builder on a template id.
  onNew: PropTypes.func.isRequired,
};
