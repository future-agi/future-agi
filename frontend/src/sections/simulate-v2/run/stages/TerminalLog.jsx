/*
  A coding agent's run as a terminal: one line per command with how it ended,
  output folded to three lines, a failed command marked red. The files it
  changed are summed in the strip when the output says so.
*/
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Button, Stack, Typography, keyframes } from "@mui/material";
import LogBar, { BarButton } from "./LogBar";
import { livePulse } from "./logStyles";
import { commandRows, fmtMs, sumMs } from "./stageLog";

const blink = keyframes`
  0%, 49%  { opacity: 1; }
  50%,100% { opacity: 0; }
`;
const FOLD = 3;
const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

export default function TerminalLog({ task, stepIndex, live }) {
  const theme = useTheme();
  const visible = useMemo(
    () => task.steps.slice(0, stepIndex + 1),
    [task.steps, stepIndex],
  );
  const rows = useMemo(() => commandRows(task, visible), [task, visible]);
  const [all, setAll] = useState(() => new Set());
  const scrollRef = useRef(null);
  const rowRefs = useRef({});

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 999999, behavior: "smooth" });
  }, [stepIndex]);
  useEffect(() => setAll(new Set()), [task.id]);

  const done = live ? rows.slice(0, -1) : rows;
  const failedRows = done.filter((r) => r.failed);
  const files = done.reduce(
    (a, r) =>
      r.files
        ? {
            n: a.n + r.files.n,
            add: a.add + r.files.add,
            del: a.del + r.files.del,
          }
        : a,
    { n: 0, add: 0, del: 0 },
  );
  const jumpRef = useRef(-1);
  const nextError = () => {
    if (!failedRows.length) return;
    jumpRef.current = (jumpRef.current + 1) % failedRows.length;
    rowRefs.current[failedRows[jumpRef.current].id]?.scrollIntoView({
      behavior: "smooth",
      block: "center",
    });
  };
  const toggle = (id) =>
    setAll((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const ink = "#fafafa"; // eslint-disable-line no-restricted-syntax -- ds: data colour
  const dim = "#a1a1aa"; // eslint-disable-line no-restricted-syntax -- ds: data colour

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
        counts={`${done.length} ${done.length === 1 ? "command" : "commands"} · ${fmtMs(sumMs(done)) || "0 ms"}${
          files.n
            ? ` · ${files.n} ${files.n === 1 ? "file" : "files"} +${files.add} −${files.del}`
            : ""
        }`}
        errors={failedRows.length}
        errorLabel="failure"
        live={live}
      >
        {failedRows.length > 0 && (
          <BarButton onClick={nextError}>Next error</BarButton>
        )}
      </LogBar>
      <Box sx={{ flex: 1, minHeight: 0, p: 2, display: "flex" }}>
        <Box
          ref={scrollRef}
          sx={{
            flex: 1,
            minHeight: 0,
            overflow: "auto",
            py: 0.75,
            borderRadius: "8px",
            // eslint-disable-next-line no-restricted-syntax -- ds: data colour
            bgcolor: theme.palette.mode === "dark" ? "#0a0a0a" : "#18181b",
            border: "1px solid",
            borderColor: "divider",
            fontFamily: MONO,
          }}
        >
          {rows.map((r) => {
            const pending = live && r.n === rows.length;
            const unfolded = all.has(r.id);
            const more = r.lines.length > FOLD;
            const text = unfolded ? r.out : r.lines.slice(0, FOLD).join("\n");
            return (
              <Box
                key={r.id}
                ref={(el) => {
                  rowRefs.current[r.id] = el;
                }}
                sx={{
                  px: 2,
                  py: 0.75,
                  bgcolor: r.failed
                    ? alpha(theme.palette.error.main, 0.1)
                    : undefined,
                }}
              >
                <Stack direction="row" alignItems="center" spacing={1.25}>
                  <Box
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      flexShrink: 0,
                      bgcolor: pending
                        ? "status.discovery.solid"
                        : r.failed
                          ? "error.main"
                          : "status.success.solid",
                      animation: pending ? livePulse : undefined,
                    }}
                  />
                  <Typography
                    sx={{
                      typography: "s2",
                      fontFamily: "inherit",
                      color: ink,
                      flex: 1,
                      minWidth: 0,
                      wordBreak: "break-all",
                    }}
                  >
                    <Box component="span" sx={{ color: dim, mr: 1 }}>
                      $
                    </Box>
                    {r.cmd}
                    {pending && (
                      <Box
                        component="span"
                        sx={{
                          ml: 0.5,
                          animation: `${blink} 1s step-end infinite`,
                        }}
                      >
                        ▊
                      </Box>
                    )}
                  </Typography>
                  {!pending && (
                    <Typography
                      sx={{
                        typography: "s3",
                        fontFamily: "inherit",
                        color: r.failed ? "error.light" : dim,
                        fontVariantNumeric: "tabular-nums",
                        flexShrink: 0,
                      }}
                    >
                      {r.exit != null && r.exit !== 0
                        ? `exit ${r.exit} · `
                        : ""}
                      {fmtMs(r.ms)}
                    </Typography>
                  )}
                </Stack>
                {!pending && r.out && (
                  <Box sx={{ pl: 2.75 }}>
                    <Typography
                      sx={{
                        typography: "s3",
                        fontFamily: "inherit",
                        color: r.failed ? "error.light" : dim,
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-word",
                        ...(!unfolded && {
                          display: "-webkit-box",
                          WebkitLineClamp: FOLD,
                          WebkitBoxOrient: "vertical",
                          overflow: "hidden",
                        }),
                      }}
                    >
                      {text}
                    </Typography>
                    {more && (
                      <Button
                        size="small"
                        color="inherit"
                        onClick={() => toggle(r.id)}
                        sx={{
                          typography: "s3",
                          minWidth: 0,
                          p: 0,
                          mt: 0.25,
                          color: dim,
                          "&:hover": { bgcolor: "transparent", color: ink },
                        }}
                      >
                        {unfolded ? "Show less" : `Show all ${r.lines.length}`}
                      </Button>
                    )}
                  </Box>
                )}
              </Box>
            );
          })}
        </Box>
      </Box>
    </Box>
  );
}
TerminalLog.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};
