import PropTypes from "prop-types";
import { useState } from "react";
import { Box, IconButton, Link, Portal, Stack, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";
import BrowserTraceDrawer from "src/pages/dashboard/error-feed/components/BrowserTraceDrawer";

const RECENT = "Picked because it's recent";
/* Why each trace is in the plan, said on hover: the issue's own examples
   first, then the ones its root cause cites, then the newest. */
const reasonOf = (i) => {
  if (i < 3) return "Picked because it's a typical example of this issue";
  if (i < 6) return "Picked because the root cause analysis cites it";
  return RECENT;
};

/* The row's actions take the outcome's place on hover or keyboard focus, so
   the message has the whole row until then. Without a mouse both show. */
const actionsSx = {
  position: "absolute",
  right: 6,
  top: 0,
  height: 1,
  opacity: 0,
  pointerEvents: "none",
  "li:hover &, li:focus-within &": { opacity: 1, pointerEvents: "auto" },
  "@media (hover: none)": {
    position: "static",
    opacity: 1,
    pointerEvents: "auto",
  },
};

/**
 * The traces an epoch is drafted from, each by what the user said. The
 * message opens the trace; the swap icon trades it for another of the issue.
 */
export default function EpochTraceList({ traces, count }) {
  const [picks, setPicks] = useState(() =>
    traces.slice(0, count).map((trace, i) => ({ trace, reason: reasonOf(i) })),
  );
  const [spares, setSpares] = useState(() => traces.slice(count));
  const [openId, setOpenId] = useState(null);
  const swap = (index) => {
    const [next, ...rest] = spares;
    setPicks((now) =>
      now.map((p, i) => (i === index ? { trace: next, reason: RECENT } : p)),
    );
    setSpares(rest);
  };

  const at = picks.findIndex((p) => p.trace.id === openId);
  const opened = at >= 0 ? picks[at].trace : null;
  const nav = {
    onClose: () => setOpenId(null),
    onPrev: () => at > 0 && setOpenId(picks[at - 1].trace.id),
    onNext: () => at < picks.length - 1 && setOpenId(picks[at + 1].trace.id),
    hasPrev: at > 0,
    hasNext: at < picks.length - 1,
  };

  return (
    <>
      <Box
        component="ul"
        aria-label="Traces in this epoch"
        sx={{
          m: 0,
          mt: 0.75,
          p: 0,
          listStyle: "none",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          overflow: "hidden",
        }}
      >
        {picks.map(({ trace, reason }, i) => (
          <Stack
            key={trace.id}
            component="li"
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              position: "relative",
              px: 1.25,
              height: 36,
              borderTop: i ? "1px solid" : 0,
              borderColor: "divider",
              "&:hover, &:focus-within": { bgcolor: "action.hover" },
              "@media (hover: hover)": {
                "&:hover, &:focus-within": {
                  pr: 8.5,
                  "& [data-outcome]": { display: "none" },
                },
              },
            }}
          >
            <Tooltip
              title={reason}
              placement="top-start"
              arrow
              describeChild
              slotProps={{ tooltip: { sx: { maxWidth: "none" } } }}
            >
              <Link
                component="button"
                type="button"
                underline="hover"
                color="text.primary"
                onClick={() => setOpenId(trace.id)}
                sx={{
                  typography: "s2",
                  flex: 1,
                  minWidth: 0,
                  height: 1,
                  textAlign: "left",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {trace.input || trace.id}
              </Link>
            </Tooltip>
            {trace.outcome === "unclear" && (
              <StatusBadge
                data-outcome
                role="warning"
                label="Unclear"
                size="sm"
                dot={false}
                sx={{ flexShrink: 0 }}
              />
            )}
            <Stack direction="row" alignItems="center" sx={actionsSx}>
              {/* The message is the way in for the keyboard. */}
              <IconButton
                size="small"
                aria-hidden
                tabIndex={-1}
                onClick={() => setOpenId(trace.id)}
                sx={{ color: "text.secondary" }}
              >
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              </IconButton>
              {spares.length > 0 && (
                <Tooltip title="Swap for another trace" arrow>
                  <IconButton
                    size="small"
                    aria-label="Swap"
                    onClick={() => swap(i)}
                    sx={{ color: "text.secondary" }}
                  >
                    <Iconify
                      icon="solar:transfer-horizontal-linear"
                      width={14}
                    />
                  </IconButton>
                </Tooltip>
              )}
            </Stack>
          </Stack>
        ))}
      </Box>
      {/* Outside the plan's drawer, which hides while a trace is open. */}
      <Portal>
        {opened?.evidence?.browser ? (
          <BrowserTraceDrawer trace={opened} {...nav} />
        ) : (
          <TraceDetailDrawerV2
            traceId={openId}
            open={!!openId}
            projectId={null}
            {...nav}
          />
        )}
      </Portal>
    </>
  );
}

EpochTraceList.propTypes = {
  traces: PropTypes.array.isRequired,
  /* How many are in the plan; the rest are there to swap in. */
  count: PropTypes.number.isRequired,
};
