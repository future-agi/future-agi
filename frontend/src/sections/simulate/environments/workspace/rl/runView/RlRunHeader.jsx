import PropTypes from "prop-types";
import { Box, IconButton, Skeleton, Stack, Typography } from "@mui/material";
import { formatCreditTotal } from "src/api/simulate-environments/runCost";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { TextLink } from "../RlTrainingGuide";
import { RlCreditsPartial } from "../RlRunsTable";
import { RL_RUNS_COPY, RL_RUN_VIEW_COPY, pct, runTitle } from "../rl.constants";
import RlMetricLine from "./RlMetricLine";

const COPY = RL_RUN_VIEW_COPY;
const bar = { bgcolor: "divider" };

// "Training runs / <name>"; a bar while the name loads, nothing after a failed read.
export function RlRunCrumb({ name, loading = false, onBack }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{
        minWidth: 0,
        typography: "s2",
        color: "text.tertiary",
        "& > button": { fontWeight: "fontWeightRegular" },
      }}
    >
      <TextLink onClick={onBack}>{COPY.crumb}</TextLink>
      {(loading || name) && <Box component="span">/</Box>}
      {loading && (
        <Typography sx={{ typography: "s2" }}>
          <Skeleton width={120} sx={bar} />
        </Typography>
      )}
      {name && (
        <OverflowTooltip title={name}>
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.primary", minWidth: 0 }}
          >
            {name}
          </Typography>
        </OverflowTooltip>
      )}
    </Stack>
  );
}
RlRunCrumb.propTypes = {
  name: PropTypes.string,
  loading: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
};

const value = (count) => (count == null ? "—" : count.toLocaleString());
// No price on this stack: said so, never 0.
const credits = (amount) =>
  amount == null ? RL_RUNS_COPY.notPriced : formatCreditTotal(amount);

// The back arrow, the run's name, what it trains and its state, then its numbers.
// Without a run it draws the same blocks as bars.
export default function RlRunHeader({ env, run = null, onBack }) {
  // A bar centred in the line box of the text it stands for, so nothing moves when it lands.
  const loadingBar = (width, line = 28) => (
    <Box
      component="span"
      sx={{ height: line, display: "flex", alignItems: "center" }}
    >
      <Skeleton variant="rounded" width={width} height={line - 10} sx={bar} />
    </Box>
  );
  const items = [
    {
      label: COPY.metrics.passRate,
      value: run ? pct(run.trainingScore.rate) : loadingBar(48),
    },
    {
      label: COPY.metrics.attempts,
      value: run ? value(run.attempts) : loadingBar(56),
    },
    {
      label: COPY.metrics.notScored,
      value: run ? value(run.unscored) : loadingBar(32),
    },
    {
      label: COPY.metrics.credits,
      tip: RL_RUNS_COPY.columns.creditsTip,
      value: run ? credits(run.credits) : loadingBar(56),
      change: run?.creditsPartial && run.credits != null && (
        <RlCreditsPartial run={run} />
      ),
    },
  ];
  const title = run && runTitle(run);
  const kind =
    run && run.kind !== "untagged" ? RL_RUNS_COPY.kinds[run.trains] : null;
  const subtitle = run && `${COPY.subtitle(env.name, run.lock?.label, kind)} ·`;

  return (
    <Stack spacing={2}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ minWidth: 0 }}
      >
        <IconButton
          size="small"
          onClick={onBack}
          aria-label={COPY.back}
          sx={{ flexShrink: 0 }}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={18} />
        </IconButton>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {run ? (
            <OverflowTooltip title={title}>
              <Typography
                noWrap
                sx={{ typography: "m3", fontWeight: "fontWeightSemiBold" }}
              >
                {title}
              </Typography>
            </OverflowTooltip>
          ) : (
            loadingBar(160, 18)
          )}
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ minWidth: 0 }}
          >
            {run ? (
              <>
                <OverflowTooltip title={subtitle}>
                  <Typography
                    noWrap
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {subtitle}
                  </Typography>
                </OverflowTooltip>
                <StatusBadge
                  status={COPY.state[run.state] ?? run.state}
                  sx={{ flexShrink: 0 }}
                />
              </>
            ) : (
              loadingBar(260, 16)
            )}
          </Stack>
        </Box>
      </Stack>

      <RlMetricLine items={items} />
    </Stack>
  );
}
RlRunHeader.propTypes = {
  env: PropTypes.shape({ name: PropTypes.string }).isRequired,
  // The run read's answer; null while it loads.
  run: PropTypes.object,
  onBack: PropTypes.func.isRequired,
};
