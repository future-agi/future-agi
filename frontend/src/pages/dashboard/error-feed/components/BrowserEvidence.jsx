import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import BrowserApp, {
  deriveState,
  focusOf,
  urlFor,
} from "src/sections/simulate-v2/run/stages/BrowserApps";
import {
  SCREEN,
  screenActionOf,
} from "src/sections/simulate-v2/_mock/computerUse";
import { shortTarget } from "src/sections/simulate-v2/run/stages/browserSteps";

/*
  What a browser or computer-use agent left as evidence: the page as it
  looked at one step (the run stage's own BrowserApp, rebuilt from the
  steps), what the agent sent at that step, and any site the browser was
  refused. Opens on the failing step; the arrows walk the others.
*/

const MONO = "ui-monospace, SFMono-Regular, monospace";

function Row({ label, children, last, tone }) {
  const cell = {
    px: 1.5,
    py: 0.75,
    borderBottom: last ? 0 : "1px solid",
    borderColor: "divider",
  };
  return (
    <>
      <Typography
        component="dt"
        fontSize="12px"
        color="text.tertiary"
        sx={{ ...cell, lineHeight: "20px", whiteSpace: "nowrap" }}
      >
        {label}
      </Typography>
      <Box
        component="dd"
        sx={{
          ...cell,
          m: 0,
          minWidth: 0,
          fontSize: "13px",
          lineHeight: "20px",
          color: tone === "fail" ? "status.danger.fg" : "text.primary",
          wordBreak: "break-word",
        }}
      >
        {children}
      </Box>
    </>
  );
}
Row.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
  last: PropTypes.bool,
  tone: PropTypes.string,
};

export default function BrowserEvidence({ browser }) {
  const steps = browser.steps || [];
  const [at, setAt] = useState(browser.failAt ?? steps.length - 1);
  if (!steps.length) return null;
  const screen = browser.control === "screen";
  const step = steps[at];
  const state = deriveState(browser.app, steps.slice(0, at + 1));
  const focus = step.focus || focusOf(step);
  const sa = screen ? screenActionOf(step) : null;
  const isFail = at === browser.failAt;
  const refused =
    browser.blocked && at >= browser.blocked.after ? browser.blocked : null;
  const action = screen
    ? `${sa.verb}${sa.args ? ` ${sa.args}` : ""}`
    : `${step.action}${step.target ? ` ${shortTarget(step.target)}` : ""}${
        step.value ? ` = "${step.value}"` : ""
      }`;

  const rows = [
    browser.task && { key: "task", label: "Task", body: browser.task },
    { key: "step", label: "Step", body: `${at + 1} of ${steps.length}` },
    {
      key: "action",
      label: screen ? "Screen action" : "Action",
      body: (
        <Box component="span" sx={{ fontFamily: MONO, fontSize: "12px" }}>
          {action}
        </Box>
      ),
      tone: isFail ? "fail" : undefined,
    },
    { key: "page", label: "Page", body: urlFor(browser.app, state) },
    screen && {
      key: "screen",
      label: "Screen",
      body: `${SCREEN.w} × ${SCREEN.h}`,
    },
    {
      key: "sites",
      label: "Allowed sites",
      body: (browser.allowed || []).join(", "),
    },
    refused && {
      key: "blocked",
      label: "Refused",
      body: `${refused.site} · ${refused.why}`,
      tone: "fail",
    },
  ].filter(Boolean);

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={0.75}
        sx={{
          px: 1.5,
          py: 0.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "action.hover",
        }}
      >
        <Iconify
          icon={screen ? "solar:monitor-linear" : "solar:window-frame-linear"}
          width={14}
          sx={{ color: "text.disabled" }}
        />
        <Typography fontSize="12px" fontWeight={600} color="text.secondary">
          {screen ? "Screen at the step" : "Page at the step"}
        </Typography>
        <Box sx={{ flex: 1 }} />
        {!isFail && browser.failAt != null && (
          <Button
            size="small"
            color="inherit"
            variant="outlined"
            onClick={() => setAt(browser.failAt)}
            sx={{ fontSize: "12px", color: "status.danger.fg" }}
          >
            Failing step
          </Button>
        )}
        <IconButton
          size="small"
          aria-label="Previous step"
          disabled={at <= 0}
          onClick={() => setAt(at - 1)}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={14} />
        </IconButton>
        <IconButton
          size="small"
          aria-label="Next step"
          disabled={at >= steps.length - 1}
          onClick={() => setAt(at + 1)}
        >
          <Iconify icon="solar:alt-arrow-right-linear" width={14} />
        </IconButton>
      </Stack>
      <Box>
        <Box
          sx={{
            p: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              borderRadius: "8px",
              overflow: "hidden",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                px: 1.25,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              <Stack direction="row" spacing={0.5}>
                {/* eslint-disable-next-line no-restricted-syntax -- ds: data colour */}
                {["#FF5F57", "#FEBC2E", "#28C840"].map((c) => (
                  <Box
                    key={c}
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      bgcolor: c,
                      opacity: 0.85,
                    }}
                  />
                ))}
              </Stack>
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  fontFamily: MONO,
                }}
              >
                {urlFor(browser.app, state)}
              </Typography>
            </Stack>
            <Box sx={{ position: "relative", height: 260 }}>
              <BrowserApp app={browser.app} state={state} focus={focus} />
            </Box>
          </Box>
        </Box>
        <Box
          component="dl"
          sx={{
            m: 0,
            alignContent: "start",
            display: "grid",
            gridTemplateColumns: "minmax(96px, max-content) minmax(0, 1fr)",
          }}
        >
          {rows.map((r, i) => (
            <Row
              key={r.key}
              label={r.label}
              tone={r.tone}
              last={i === rows.length - 1}
            >
              {r.body}
            </Row>
          ))}
        </Box>
      </Box>
    </Box>
  );
}

BrowserEvidence.propTypes = {
  browser: PropTypes.shape({
    control: PropTypes.string,
    task: PropTypes.string,
    app: PropTypes.string,
    steps: PropTypes.array,
    failAt: PropTypes.number,
    allowed: PropTypes.array,
    blocked: PropTypes.object,
  }).isRequired,
};
