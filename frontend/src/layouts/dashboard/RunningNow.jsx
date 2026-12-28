import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  IconButton,
  List,
  ListItemButton,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { useActiveWork } from "src/api/simulate-environments/activeWork";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { fToNow } from "src/utils/format-time";
import { statusColors } from "src/utils/runStatus";

const env = paths.dashboard.simulate.environments;
const KINDS = {
  run: {
    href: (one) => env.execution(one.environment_id, one.run_test_id, one.id),
  },
  fix: {
    href: (one) => env.improvement(one.environment_id, one.id),
  },
  build: { href: (one) => env.detail(one.environment_id) },
};
const COPY = {
  title: "Running now",
  build: "Build",
  waiting: "Needs your answer",
  close: "Close",
  running: (n) => `${n} running`,
  needsAnswer: (n) => `${n} waiting`,
  started: (at) => `started ${fToNow(at)}`,
};

const ROW_FOCUS = {
  "&:focus-visible": {
    outline: (theme) => `2px solid ${theme.palette.primary.main}`,
    outlineOffset: "-2px",
  },
};

// Beside words that say the same, so it is hidden from screen readers.
function StateDot({ state }) {
  return (
    <Box
      component="span"
      aria-hidden="true"
      sx={{
        width: 6,
        height: 6,
        flexShrink: 0,
        borderRadius: "50%",
        bgcolor: (theme) =>
          statusColors(theme, state === "running" ? "info" : "warning").solid,
      }}
    />
  );
}
StateDot.propTypes = { state: PropTypes.string };

/**
 * The side menu's count of active runs, fixes and builder jobs, shown only
 * while there are some. It opens a short list; each row opens the work itself.
 */
export default function RunningNow({ collapsed = false }) {
  const items = useActiveWork();
  const [anchor, setAnchor] = useState(null);
  const known = items.filter((one) => KINDS[one.kind]);
  const running = known.filter((one) => one.state === "running");
  const waiting = known.filter((one) => one.state === "waiting");
  if (!known.length) return null;

  const close = () => setAnchor(null);
  const label = [
    running.length && COPY.running(running.length),
    waiting.length && COPY.needsAnswer(waiting.length),
  ]
    .filter(Boolean)
    .join(" · ");
  const dot = <StateDot state={running.length ? "running" : "waiting"} />;

  return (
    <>
      <Tooltip title={collapsed ? label : ""} placement="right">
        <ButtonBase
          aria-label={label}
          aria-haspopup="dialog"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{
            ...ROW_FOCUS,
            height: 24,
            borderRadius: "6px",
            gap: 1,
            typography: "s3",
            color: "text.primary",
            "&:hover": { bgcolor: "action.hover" },
            ...(collapsed
              ? { width: 36, gap: 0.5 }
              : {
                  width: (theme) => `calc(100% - ${theme.spacing(1)})`,
                  mx: 0.5,
                  px: 1,
                  justifyContent: "flex-start",
                }),
          }}
        >
          {dot}
          {collapsed ? running.length || waiting.length : label}
        </ButtonBase>
      </Tooltip>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-label": COPY.title,
            sx: { width: 320, maxHeight: 420, ml: 1 },
          },
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ pl: 2, pr: 1, pt: 1 }}
        >
          <Typography sx={{ typography: "m3" }}>{COPY.title}</Typography>
          <IconButton size="small" aria-label={COPY.close} onClick={close}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <List dense sx={{ px: 1, pb: 1 }}>
          {[...waiting, ...running].map((one) => (
            <ListItemButton
              key={`${one.kind}:${one.id}`}
              component={RouterLink}
              href={KINDS[one.kind].href(one)}
              onClick={close}
              sx={{ px: 1, py: 0.75, gap: 1, borderRadius: "6px" }}
            >
              <StateDot state={one.state} />
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography noWrap sx={{ typography: "s2", fontWeight: 500 }}>
                  {one.name}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.secondary" }}
                >
                  {[
                    // A build is named after its environment.
                    one.kind === "build" ? COPY.build : one.environment_name,
                    one.state === "waiting"
                      ? COPY.waiting
                      : COPY.started(one.started_at),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              </Box>
            </ListItemButton>
          ))}
        </List>
      </Popover>
    </>
  );
}

RunningNow.propTypes = { collapsed: PropTypes.bool };
