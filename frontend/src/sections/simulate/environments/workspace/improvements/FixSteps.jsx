import PropTypes from "prop-types";
import { useLocation } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  checkRunHref,
  formatTimeRemaining,
  heldToRows,
  measuredNotice,
  queueBanner,
  stepRows,
} from "./fixRunView";

const NUM = { fontVariantNumeric: "tabular-nums" };

function StateIcon({ state }) {
  if (state === "now") {
    return (
      <Box
        sx={{
          width: 11,
          height: 11,
          borderRadius: "50%",
          flexShrink: 0,
          border: "1.5px solid",
          borderColor: "primary.main",
          borderTopColor: "transparent",
          animation: "fix-step-spin 0.7s linear infinite",
          "@keyframes fix-step-spin": { to: { transform: "rotate(360deg)" } },
        }}
      />
    );
  }
  return (
    <Iconify
      icon={
        state === "done" ? "solar:check-circle-linear" : "solar:circle-linear"
      }
      width={16}
      sx={{
        color: state === "done" ? "text.primary" : "text.disabled",
        flexShrink: 0,
      }}
    />
  );
}
StateIcon.propTypes = { state: PropTypes.string };

const iconCell = {
  width: 16,
  height: 20,
  display: "grid",
  placeItems: "center",
  flexShrink: 0,
};
const labelCell = {
  typography: "s2",
  width: 128,
  flexShrink: 0,
  lineHeight: "20px",
};

// The design's step list (ImprovementStages): one row per engine step, the
// current one spinning, then what the search is held to.
export default function FixSteps({ fix, runTestId }) {
  const location = useLocation();
  const rows = stepRows(fix);
  const variationsHref = checkRunHref(fix, "variations");
  const sourceHref =
    runTestId && fix.source_run_id
      ? paths.dashboard.simulate.environments.execution(
          fix.environment_id,
          runTestId,
          fix.source_run_id,
        )
      : null;
  const heldTo = heldToRows(fix);
  const notice = measuredNotice(fix);
  const timeLeft = formatTimeRemaining(fix.estimated_seconds_remaining);
  const queue = queueBanner(fix);
  return (
    <Box
      data-testid="fix-steps"
      sx={{
        mb: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      {queue && (
        <Stack
          data-testid="epoch-queue-banner"
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 2,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Iconify
            icon="solar:clock-circle-linear"
            width={16}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{
                typography: "s2",
                fontWeight: 600,
                color: "text.primary",
                ...NUM,
              }}
            >
              {queue.headline}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {queue.subline}
            </Typography>
          </Box>
          {queue.wait && (
            <Typography
              data-testid="epoch-queue-wait"
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "text.secondary",
                px: 1,
                py: 0.25,
                borderRadius: "6px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                flexShrink: 0,
                ...NUM,
              }}
            >
              {queue.wait}
            </Typography>
          )}
        </Stack>
      )}
      {timeLeft && (
        <Stack
          data-testid="epoch-time-remaining"
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2,
            py: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Iconify
            icon="solar:clock-circle-linear"
            width={16}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 500,
              color: "text.secondary",
              ...NUM,
            }}
          >
            {timeLeft}
          </Typography>
        </Stack>
      )}
      {rows.map((row, i) => {
        const quiet = row.state === "todo";
        const [text, ...subs] = row.lines;
        return (
          <Stack
            key={row.id}
            data-testid={`step-${row.id}`}
            data-state={row.state}
            direction="row"
            alignItems="flex-start"
            spacing={1.5}
            sx={{
              px: 2,
              py: 1,
              ...(i > 0 && { borderTop: "1px solid", borderColor: "divider" }),
            }}
          >
            <Box sx={iconCell}>
              <StateIcon state={row.state} />
            </Box>
            <Typography
              sx={{
                ...labelCell,
                fontWeight: quiet ? 500 : 600,
                color: quiet ? "text.subtitle" : "text.primary",
              }}
            >
              {row.label}
            </Typography>
            <Box flex={1} minWidth={0}>
              {text && (
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: quiet ? 400 : 600,
                    color: quiet ? "text.subtitle" : "text.primary",
                    lineHeight: "20px",
                    ...NUM,
                  }}
                >
                  {text}
                </Typography>
              )}
              {!quiet &&
                subs.map((sub, n) => (
                  <Typography
                    // A diagnosis can name the same cause twice.
                    // eslint-disable-next-line react/no-array-index-key
                    key={n}
                    sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}
                  >
                    {sub}
                  </Typography>
                ))}
            </Box>
            {row.id === "variations" && !quiet && variationsHref && (
              <Button variant="outlined"
                size="small"
                component={RouterLink}
                href={variationsHref}
                state={{ backTo: location.pathname }}
                endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
                sx={{ color: "text.secondary", flexShrink: 0, minWidth: 0 }}
              >
                Open variations run
              </Button>
            )}
            {row.id === "reproduce" &&
              sourceHref &&
              fix.source_run_number != null && (
                <Button variant="outlined"
                  size="small"
                  component={RouterLink}
                  href={sourceHref}
                  state={{ backTo: location.pathname }}
                  endIcon={
                    <Iconify icon="solar:arrow-right-linear" width={14} />
                  }
                  sx={{ color: "text.secondary", flexShrink: 0, minWidth: 0 }}
                >
                  {`Environment Run ${fix.source_run_number}`}
                </Button>
              )}
          </Stack>
        );
      })}
      <Stack
        data-testid="held-to"
        direction="row"
        alignItems="flex-start"
        spacing={1.5}
        sx={{ px: 2, py: 1, borderTop: "1px solid", borderColor: "divider" }}
      >
        <Box sx={iconCell}>
          <Iconify
            icon="solar:shield-check-linear"
            width={16}
            sx={{ color: "text.secondary" }}
          />
        </Box>
        <Typography sx={{ ...labelCell, fontWeight: 600 }}>Held to</Typography>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Stack direction="row" flexWrap="wrap" columnGap={2} rowGap={0.25}>
            {heldTo.map((c) => (
              <Typography
                key={c.label}
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  lineHeight: "20px",
                }}
              >
                {`${c.label} · `}
                <Box
                  component="span"
                  sx={{ color: "text.primary", fontWeight: 600 }}
                >
                  {c.value}
                </Box>
              </Typography>
            ))}
          </Stack>
          {notice && (
            <Typography
              data-testid="measured-notice"
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
            >
              {notice}
            </Typography>
          )}
        </Box>
      </Stack>
    </Box>
  );
}

FixSteps.propTypes = {
  fix: PropTypes.object.isRequired,
  runTestId: PropTypes.string,
};
