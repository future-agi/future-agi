/*
  A tool, MCP or API agent's run as a call log: one row per call, newest at the
  bottom, arguments and result a click away. Errors are red; "Errors only"
  narrows the log to them.
*/
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import LogBar, { BarButton } from "./LogBar";
import { livePulse } from "./logStyles";
import { fmtMs, prettyResult, shortArgs, sumMs, toolRows } from "./stageLog";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";
const COLS = "28px minmax(110px, 160px) minmax(0, 1fr) 16px 72px 20px";

function Code({ label, children, tone }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: "text.tertiary",
          mb: 0.5,
        }}
      >
        {label}
      </Typography>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 1.25,
          borderRadius: "6px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          typography: "s3",
          fontFamily: MONO,
          color: tone || "text.primary",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          maxHeight: 220,
          overflow: "auto",
        }}
      >
        {children}
      </Box>
    </Box>
  );
}
Code.propTypes = {
  label: PropTypes.string,
  children: PropTypes.node,
  tone: PropTypes.string,
};

const DOT = {
  ok: "status.success.solid",
  warn: "warning.main",
  error: "error.main",
};

export default function ToolLog({ task, stepIndex, live }) {
  const theme = useTheme();
  const visible = useMemo(
    () => task.steps.slice(0, stepIndex + 1),
    [task.steps, stepIndex],
  );
  const rows = useMemo(() => toolRows(task, visible), [task, visible]);
  const [open, setOpen] = useState(() => new Set());
  const [errorsOnly, setErrorsOnly] = useState(false);
  const scrollRef = useRef(null);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 999999, behavior: "smooth" });
  }, [stepIndex]);
  /* Another run, another log. */
  useEffect(() => {
    setOpen(new Set());
    setErrorsOnly(false);
  }, [task.id]);

  const done = live ? rows.slice(0, -1) : rows;
  const errors = done.filter((r) => r.status === "error").length;
  const shown = errorsOnly ? rows.filter((r) => r.status === "error") : rows;
  const toggle = (id) =>
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
      }}
    >
      <LogBar
        counts={`${done.length} ${done.length === 1 ? "call" : "calls"} · ${fmtMs(sumMs(done)) || "0 ms"}`}
        errors={errors}
        errorLabel="error"
        live={live}
      >
        {errors > 0 && (
          <BarButton
            active={errorsOnly}
            onClick={() => setErrorsOnly((v) => !v)}
          >
            Errors only
          </BarButton>
        )}
      </LogBar>
      <Box
        ref={scrollRef}
        sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
      >
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: COLS,
              columnGap: 1.5,
              px: 1.75,
              py: 0.75,
              borderBottom: "1px solid",
              borderColor: "divider",
              typography: "s3",
              fontWeight: 600,
              color: "text.tertiary",
            }}
          >
            <span>#</span>
            <span>Tool</span>
            <span>Arguments</span>
            <span />
            <Box component="span" sx={{ textAlign: "right" }}>
              Time
            </Box>
            <span />
          </Box>
          {shown.length === 0 && (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", p: 1.75 }}
            >
              No errors
            </Typography>
          )}
          {shown.map((r) => {
            const pending = live && r.n === rows.length;
            const isOpen = open.has(r.id) && !pending;
            const bad = r.status === "error";
            return (
              <Box
                key={r.id}
                sx={{
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  "&:last-child": { borderBottom: 0 },
                  bgcolor: bad
                    ? alpha(theme.palette.error.main, 0.05)
                    : undefined,
                }}
              >
                <Box
                  role="button"
                  tabIndex={0}
                  aria-expanded={isOpen}
                  onClick={() => !pending && toggle(r.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      if (!pending) toggle(r.id);
                    }
                  }}
                  sx={{
                    display: "grid",
                    gridTemplateColumns: COLS,
                    columnGap: 1.5,
                    alignItems: "center",
                    px: 1.75,
                    py: 0.875,
                    cursor: pending ? "default" : "pointer",
                    "&:hover": {
                      bgcolor: pending ? undefined : "action.hover",
                    },
                  }}
                >
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {r.n}
                  </Typography>
                  <Typography
                    noWrap
                    sx={{
                      typography: "s2",
                      fontWeight: 600,
                      fontFamily: MONO,
                      color: bad ? "error.main" : "text.primary",
                    }}
                  >
                    {r.tool}
                  </Typography>
                  <Typography
                    noWrap
                    sx={{
                      typography: "s3",
                      fontFamily: MONO,
                      color: "text.secondary",
                    }}
                  >
                    {shortArgs(r.args)}
                  </Typography>
                  <Box
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      bgcolor: pending
                        ? "status.discovery.solid"
                        : DOT[r.status],
                      animation: pending ? livePulse : undefined,
                    }}
                  />
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      fontVariantNumeric: "tabular-nums",
                      textAlign: "right",
                    }}
                  >
                    {pending ? "running" : fmtMs(r.ms)}
                  </Typography>
                  <Iconify
                    icon={
                      isOpen
                        ? "solar:alt-arrow-up-linear"
                        : "solar:alt-arrow-down-linear"
                    }
                    width={14}
                    sx={{
                      color: "text.tertiary",
                      visibility: pending ? "hidden" : "visible",
                    }}
                  />
                </Box>
                {isOpen && (
                  <Stack spacing={1.25} sx={{ px: 1.75, pb: 1.5, pl: 6.5 }}>
                    <Code label="Arguments">
                      {JSON.stringify(r.args, null, 2)}
                    </Code>
                    {r.status !== "ok" && r.note && (
                      <Code
                        label={bad ? "Error" : "Warning"}
                        tone={bad ? "error.main" : "warning.main"}
                      >
                        {r.note}
                      </Code>
                    )}
                    <Code label="Result">{prettyResult(r.result)}</Code>
                  </Stack>
                )}
              </Box>
            );
          })}
        </Box>
      </Box>
    </Box>
  );
}
ToolLog.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};
