import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  CircularProgress,
  IconButton,
  LinearProgress,
  List,
  ListItem,
  ListItemButton,
  ListSubheader,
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

const env = paths.dashboard.simulate.environments;
const HREFS = {
  run: (one) => env.execution(one.environment_id, one.run_test_id, one.id),
  fix: (one) => env.improvement(one.environment_id, one.id),
  build: (one) => env.detail(one.environment_id),
};
const hrefOf = (one) => HREFS[one.kind](one);
const keyOf = (one) => `${one.kind}:${one.id}`;

const COPY = {
  title: "Activity",
  close: "Close",
  empty: "Nothing yet",
  emptyHint: "Your runs, builds and epochs show here.",
  needsYou: "Needs you",
  running: "Running",
  finished: "Finished",
  build: "Build",
  paused: "paused until you answer",
  answer: "Answer",
  dismiss: "Dismiss notification",
  alert: (name) => `${name} needs your answer`,
  progress: (done, total) => `${done} of ${total} scenarios`,
  started: (at) => `started ${fToNow(at)}`,
  passed: (rate) => `${Math.round(rate)}% passed`,
  broke: "didn't finish",
  label: ({ waiting, failed, running }) => {
    const parts = [
      waiting && `${waiting} need${waiting === 1 ? "s" : ""} you`,
      failed && `${failed} didn't finish`,
      running && `${running} running`,
    ].filter(Boolean);
    return parts.length ? `Activity: ${parts.join(", ")}` : "Activity";
  },
};
const ALERT_MS = 10_000;

// The newest failure the reader has already opened the panel on.
const SEEN_KEY = "activity-seen-failure";
const readSeen = () => {
  try {
    return localStorage.getItem(SEEN_KEY) ?? "";
  } catch {
    return "";
  }
};
const saveSeen = (at) => {
  try {
    localStorage.setItem(SEEN_KEY, at);
  } catch {
    // Without storage the dot comes back on the next visit.
  }
};

// Says once, on whatever page the reader is, that work has stopped for their
// answer. What was already waiting when the app opened is left to the icon.
function useWaitingAlert(items, ready) {
  const known = useRef(null);
  useEffect(() => {
    if (!ready) return;
    const waiting = items.filter((one) => one.state === "waiting");
    const before = known.current;
    known.current = new Set(waiting.map(keyOf));
    if (!before) return;
    waiting
      .filter((one) => !before.has(keyOf(one)))
      .filter((one) => window.location.pathname !== hrefOf(one))
      .forEach((one) =>
        enqueueSnackbar(COPY.alert(one.name), {
          key: `activity:${keyOf(one)}`,
          preventDuplicate: true,
          variant: "warning",
          autoHideDuration: ALERT_MS,
          action: (snackbarId) => (
            <Stack direction="row" alignItems="center" spacing={0.5}>
              <Button
                size="small"
                variant="outlined"
                component={RouterLink}
                href={hrefOf(one)}
                onClick={() => closeSnackbar(snackbarId)}
              >
                {COPY.answer}
              </Button>
              <IconButton
                size="small"
                aria-label={COPY.dismiss}
                onClick={() => closeSnackbar(snackbarId)}
              >
                <Iconify icon="solar:close-linear" width={16} />
              </IconButton>
            </Stack>
          ),
        }),
      );
  }, [items, ready]);
}

const Spinner = ({ size }) => (
  <CircularProgress
    aria-hidden
    size={size}
    thickness={4}
    sx={{
      color: "status.info.solid",
      "@media (prefers-reduced-motion: reduce)": { animation: "none" },
    }}
  />
);
Spinner.propTypes = { size: PropTypes.number.isRequired };

// What the row's words say too, so it is hidden from screen readers.
function StateMark({ state }) {
  if (state === "running") return <Spinner size={14} />;
  if (state === "waiting")
    return (
      <Box
        sx={{
          width: 8,
          height: 8,
          borderRadius: "50%",
          bgcolor: "status.warning.solid",
        }}
      />
    );
  return (
    <Iconify
      icon={
        state === "failed"
          ? "solar:close-circle-linear"
          : "solar:check-circle-linear"
      }
      width={16}
      sx={{
        color: state === "failed" ? "status.danger.fg" : "status.success.fg",
      }}
    />
  );
}
StateMark.propTypes = { state: PropTypes.string };

const detailOf = (one) => {
  // A build is named after its environment.
  const where = one.kind === "build" ? COPY.build : one.environment_name;
  const counted = one.state === "running" && one.total > 0;
  const what = {
    waiting: [COPY.paused],
    running: [
      counted
        ? COPY.progress(one.done, one.total)
        : COPY.started(one.started_at),
    ],
    finished: [
      one.pass_rate != null && COPY.passed(one.pass_rate),
      one.finished_at && fToNow(one.finished_at),
    ],
    failed: [COPY.broke, one.finished_at && fToNow(one.finished_at)],
  }[one.state];
  return [where, ...what].filter(Boolean).join(" · ");
};

function ActivityRow({ one, onOpen }) {
  const waiting = one.state === "waiting";
  return (
    <ListItem
      disablePadding
      secondaryAction={
        waiting && (
          <Button
            size="small"
            variant="outlined"
            component={RouterLink}
            href={hrefOf(one)}
            onClick={onOpen}
          >
            {COPY.answer}
          </Button>
        )
      }
    >
      <ListItemButton
        component={RouterLink}
        href={hrefOf(one)}
        onClick={onOpen}
        sx={{
          px: 1,
          py: 0.75,
          gap: 1.25,
          borderRadius: 0.75,
          alignItems: "flex-start",
        }}
      >
        <Box
          aria-hidden
          sx={{
            width: 16,
            height: 18,
            flexShrink: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <StateMark state={one.state} />
        </Box>
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
            {one.name}
          </Typography>
          <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
            {detailOf(one)}
          </Typography>
          {one.state === "running" && one.total > 0 && (
            <LinearProgress
              aria-hidden
              variant="determinate"
              value={Math.min(100, (one.done / one.total) * 100)}
              sx={{
                mt: 0.75,
                height: 3,
                borderRadius: 0.5,
                bgcolor: "divider",
                "& .MuiLinearProgress-bar": { bgcolor: "status.info.solid" },
              }}
            />
          )}
        </Box>
      </ListItemButton>
    </ListItem>
  );
}
ActivityRow.propTypes = {
  one: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
};

function ActivityGroup({ title, items, onOpen }) {
  if (!items.length) return null;
  return (
    <List
      dense
      disablePadding
      aria-label={title}
      subheader={
        <ListSubheader
          disableSticky
          component="div"
          sx={{
            px: 1,
            pt: 1,
            pb: 0.25,
            typography: "s3",
            color: "text.secondary",
            bgcolor: "transparent",
          }}
        >
          {title}
        </ListSubheader>
      }
    >
      {items.map((one) => (
        <ActivityRow key={keyOf(one)} one={one} onOpen={onOpen} />
      ))}
    </List>
  );
}
ActivityGroup.propTypes = {
  title: PropTypes.string.isRequired,
  items: PropTypes.arrayOf(PropTypes.object).isRequired,
  onOpen: PropTypes.func.isRequired,
};

/**
 * The side menu's status icon for runs, builds and epochs. It is always there:
 * a ring while work runs, a count while something waits for the reader, and a
 * dot when work broke since they last looked. It opens the list of all three.
 */
export default function Activity({ collapsed = false }) {
  const { allowed, ready, items: all } = useActiveWork();
  const items = all.filter((one) => HREFS[one.kind]);
  const [anchor, setAnchor] = useState(null);
  const [seen, setSeen] = useState(readSeen);
  useWaitingAlert(items, ready);
  if (!allowed) return null;

  const of = (...states) => items.filter((one) => states.includes(one.state));
  const waiting = of("waiting");
  const running = of("running");
  const done = of("finished", "failed");
  const failed = of("failed").filter((one) => (one.finished_at ?? "") > seen);
  const label = COPY.label({
    waiting: waiting.length,
    failed: failed.length,
    running: running.length,
  });

  const open = (event) => {
    setAnchor(event.currentTarget);
    if (!failed.length) return;
    const newest = failed
      .map((one) => one.finished_at)
      .sort()
      .at(-1);
    saveSeen(newest);
    setSeen(newest);
  };
  const close = () => setAnchor(null);
  // One signal at a time, the one that asks most of the reader.
  const busy = !waiting.length && !failed.length && running.length > 0;

  return (
    <>
      <Tooltip title={anchor ? "" : label} placement="right">
        <IconButton
          size="small"
          aria-label={label}
          aria-haspopup="dialog"
          aria-expanded={Boolean(anchor)}
          onClick={open}
          sx={{
            position: "relative",
            flexShrink: 0,
            color: "text.secondary",
            ...(anchor && { bgcolor: "action.selected" }),
          }}
        >
          <Iconify icon="solar:history-linear" width={16} />
          {busy && (
            <Box
              sx={{
                position: "absolute",
                inset: 0,
                m: "auto",
                width: 24,
                height: 24,
                display: "flex",
              }}
            >
              <Spinner size={24} />
            </Box>
          )}
          {waiting.length > 0 && (
            <Box
              component="span"
              sx={{
                position: "absolute",
                top: -3,
                right: -3,
                minWidth: 14,
                height: 14,
                px: 0.25,
                borderRadius: "7px",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                typography: "s3",
                lineHeight: 1,
                fontWeight: 600,
                color: "background.paper",
                bgcolor: "status.warning.fg",
              }}
            >
              {waiting.length}
            </Box>
          )}
          {!waiting.length && failed.length > 0 && (
            <Box
              component="span"
              data-testid="activity-failed"
              sx={{
                position: "absolute",
                top: 2,
                right: 2,
                width: 7,
                height: 7,
                borderRadius: "50%",
                bgcolor: "status.danger.solid",
              }}
            />
          )}
        </IconButton>
      </Tooltip>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={close}
        anchorOrigin={
          collapsed
            ? { vertical: "top", horizontal: "right" }
            : { vertical: "bottom", horizontal: "left" }
        }
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-label": COPY.title,
            sx: {
              width: 380,
              maxHeight: 520,
              ...(collapsed ? { ml: 1 } : { mt: 0.75 }),
            },
          },
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ pl: 2, pr: 1, pt: 1 }}
        >
          <Typography sx={{ typography: "m1", fontWeight: 600 }}>
            {COPY.title}
          </Typography>
          <IconButton size="small" aria-label={COPY.close} onClick={close}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ px: 1, pb: 1 }}>
          <ActivityGroup title={COPY.needsYou} items={waiting} onOpen={close} />
          <ActivityGroup title={COPY.running} items={running} onOpen={close} />
          <ActivityGroup title={COPY.finished} items={done} onOpen={close} />
          {!waiting.length && !running.length && !done.length && (
            <Stack spacing={0.25} sx={{ px: 1, py: 1.5 }}>
              <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                {COPY.empty}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {COPY.emptyHint}
              </Typography>
            </Stack>
          )}
        </Box>
      </Popover>
    </>
  );
}

Activity.propTypes = { collapsed: PropTypes.bool };
