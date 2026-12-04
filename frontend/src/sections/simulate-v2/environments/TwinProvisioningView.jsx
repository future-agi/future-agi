import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Stack,
  Typography,
  CircularProgress,
  IconButton,
  Tooltip,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import AssistantConsole from "../assistant/AssistantConsole";
import { SectionCard } from "../components/primitives";
import BuildStreamNote from "./BuildStreamNote";
import TwinLogo from "../components/TwinLogo";
import { twinById } from "../_mock/twins";

/*
  Phases the twin runtime steps through when standing up a fresh
  environment. Each phase's dwell keeps the prototype under ~6s while
  the real system would stream progress as each hits.
*/
const PHASES = [
  {
    key: "provision",
    title: "Setting up the sandboxes",
    subtitle: "One sandbox for each app you picked",
    dwell: 1500,
  },
  {
    key: "seed",
    title: "Seeding the starting state",
    subtitle: "Turning your description into each app's starting data",
    dwell: 1200,
  },
  {
    key: "rotate",
    title: "Creating test sign-ins",
    subtitle: "Each run signs in to the sandboxes with a fresh test account",
    dwell: 900,
  },
  {
    key: "probe",
    title: "Checking each app answers",
    subtitle: "A first request to every sandbox",
    dwell: 1100,
  },
];

/* What each sandbox reports as a step lands: a short result, not a log. */
function resultFor(phaseKey, serviceId) {
  const n = serviceId?.length || 4;
  return (
    {
      provision: "Started",
      seed: `${18 + ((n * 3) % 40)} records`,
      rotate: "Signed in",
      probe: `${40 + ((n * 7) % 90)} ms`,
    }[phaseKey] || "—"
  );
}

/*
  The builder narrates each phase the way every other build does: a titled
  turn whose steps arrive one at a time (an app, then what it reported).
*/
const STEP_MS = 320;

/**
 * Inline "setting up" view for a freshly composed SaaS sandbox environment.
 *
 * Same shape as every other build: the builder narrates in the chat on the
 * left, and the right shows the build as spec-sheet panels — what step is
 * running, and what each app's sandbox has reported so far. Fires `onDone`
 * once every phase has landed; the parent flips twinBacking.status to
 * "ready" which swaps this view for the review layout.
 */
export default function TwinProvisioningView({ env, envState, onDone }) {
  const navigate = useNavigate();
  const rawServices = envState?.twinBacking?.services;
  const services = useMemo(() => rawServices || [], [rawServices]);
  const [phaseIdx, setPhaseIdx] = useState(0);
  const [turns, setTurns] = useState([]);
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;
  const doneAll = phaseIdx >= PHASES.length;

  /* Advance one phase at a time; onDone fires shortly after the last. */
  useEffect(() => {
    if (doneAll) {
      const t = setTimeout(() => onDoneRef.current?.(), 600);
      return () => clearTimeout(t);
    }
    const t = setTimeout(
      () => setPhaseIdx((i) => i + 1),
      PHASES[phaseIdx].dwell,
    );
    return () => clearTimeout(t);
  }, [phaseIdx, doneAll]);

  /* Chat: open the turn as the phase begins, then add its steps in turn. */
  useEffect(() => {
    const timers = [];
    const phase = PHASES[phaseIdx];
    const turnId = phase ? `phase-${phase.key}` : "done";
    if (!phase) {
      setTurns((prev) => [
        ...prev,
        {
          id: turnId,
          role: "builder",
          title: "Sandbox ready",
          steps: [
            {
              kind: "note",
              text: `All ${services.length} app${services.length === 1 ? "" : "s"} answered. Opening the environment for review.`,
            },
          ],
        },
      ]);
      return undefined;
    }
    setTurns((prev) => [
      ...prev,
      {
        id: turnId,
        role: "builder",
        title: phase.title,
        steps: [{ kind: "think", text: phase.subtitle }],
      },
    ]);
    services.forEach((sId, i) => {
      timers.push(
        setTimeout(
          () =>
            setTurns((prev) =>
              prev.map((t) =>
                t.id === turnId
                  ? {
                      ...t,
                      steps: [
                        ...t.steps,
                        {
                          kind: "tool",
                          label: twinById(sId)?.name || sId,
                          result: resultFor(phase.key, sId),
                        },
                      ],
                    }
                  : t,
              ),
            ),
          STEP_MS * (i + 1),
        ),
      );
    });
    return () => timers.forEach(clearTimeout);
  }, [phaseIdx, services]);

  const count = services.length;
  const running = !doneAll;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* header — name, status and one line, as the review layout has it */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{
          px: 3,
          py: 1.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Tooltip arrow title="Back to environments">
          <IconButton
            size="small"
            onClick={() => navigate(paths.dashboard.simulate.environments)}
            aria-label="Back to environments"
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={16} />
          </IconButton>
        </Tooltip>
        <Box flex={1} minWidth={0}>
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography noWrap sx={{ typography: "s1_2", fontWeight: 600 }}>
              {env?.name}
            </Typography>
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{
                px: 1.25,
                py: 0.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: running
                  ? "status.discovery.border"
                  : "status.success.border",
                bgcolor: running ? "status.discovery.bg" : "status.success.bg",
                color: running ? "status.discovery.fg" : "status.success.fg",
                flexShrink: 0,
              }}
            >
              <Box
                sx={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  bgcolor: running
                    ? "status.discovery.solid"
                    : "status.success.solid",
                  animation: running
                    ? "twin-pulse 1.4s ease-in-out infinite"
                    : undefined,
                  "@keyframes twin-pulse": {
                    "0%,100%": { opacity: 0.4 },
                    "50%": { opacity: 1 },
                  },
                }}
              />
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {running ? "Building" : "Ready"}
              </Typography>
            </Stack>
          </Stack>
          <Typography noWrap sx={{ typography: "s2", color: "text.subtitle" }}>
            {envState?.agent?.name
              ? `${envState.agent.name}'s environment — setting up ${count} sandbox${count === 1 ? "" : "es"}`
              : `Setting up ${count} sandbox${count === 1 ? "" : "es"}`}
          </Typography>
        </Box>
      </Stack>

      {/* one surface split by a single rule, like the review screen */}
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          display: "grid",
          gridTemplateColumns: { xs: "1fr", lg: "minmax(340px, 400px) 1fr" },
        }}
      >
        <Box
          sx={{
            height: "100%",
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
            borderStyle: "solid",
            borderWidth: 0,
            borderColor: "divider",
            borderRightWidth: { xs: 0, lg: 1 },
            borderBottomWidth: { xs: 1, lg: 0 },
          }}
        >
          <AssistantConsole
            turns={turns}
            running={running}
            chips={[]}
            onSend={() => {}}
            onChip={() => {}}
            frozen
            frozenReason="The sandboxes are still being set up"
          />
        </Box>

        <Box
          sx={{
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "auto",
            px: 2.5,
            pt: 2,
            pb: 3,
            bgcolor: "background.paper",
          }}
        >
          {running ? (
            <BuildStreamNote
              label={PHASES[phaseIdx].title}
              count={phaseIdx}
              total={PHASES.length}
            />
          ) : (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ px: 0.5, mb: 2 }}
            >
              <Iconify
                icon="solar:check-circle-linear"
                width={14}
                sx={{ color: "status.success.fg" }}
              />
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                Sandboxes are ready
              </Typography>
            </Stack>
          )}
          <StepsPanel phaseIdx={phaseIdx} />
          <AppsPanel services={services} phaseIdx={phaseIdx} />
        </Box>
      </Box>
    </Box>
  );
}
TwinProvisioningView.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  onDone: PropTypes.func,
};

/* ── panels ──────────────────────────────────────────────────────────── */

const cell = { typography: "s2", py: 1, px: 1.5 };
const head = {
  typography: "s3",
  color: "text.tertiary",
  py: 0.75,
  px: 1.5,
  fontWeight: 500,
};

/* One result cell: waiting, running, or what landed. */
function ResultCell({ state, children }) {
  if (state === "running")
    return (
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        spacing={0.75}
        sx={{ color: "text.secondary" }}
      >
        <CircularProgress size={11} thickness={5} color="inherit" />
        <span>Running…</span>
      </Stack>
    );
  if (state === "done")
    return <Box sx={{ color: "status.success.fg" }}>{children}</Box>;
  return <Box sx={{ color: "text.disabled" }}>—</Box>;
}
ResultCell.propTypes = { state: PropTypes.string, children: PropTypes.node };

const stateOf = (i, phaseIdx) =>
  i < phaseIdx ? "done" : i === phaseIdx ? "running" : "pending";

function StepsPanel({ phaseIdx }) {
  return (
    <SectionCard
      title="Setup"
      subtitle="What happens before the first run"
      sx={{ mb: 2 }}
    >
      <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
        <Box component="thead">
          <Box component="tr" sx={{ borderBottom: 1, borderColor: "divider" }}>
            <Box component="th" sx={{ ...head, textAlign: "left", width: 220 }}>
              Step
            </Box>
            <Box component="th" sx={{ ...head, textAlign: "left" }}>
              What it does
            </Box>
            <Box
              component="th"
              sx={{ ...head, textAlign: "right", width: 120 }}
            >
              Result
            </Box>
          </Box>
        </Box>
        <Box component="tbody">
          {PHASES.map((p, i) => {
            const st = stateOf(i, phaseIdx);
            return (
              <Box
                component="tr"
                key={p.key}
                sx={{ borderBottom: 1, borderColor: "divider" }}
              >
                <Box component="td" sx={{ ...cell, fontWeight: 500 }}>
                  {p.title}
                </Box>
                <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                  {p.subtitle}
                </Box>
                <Box
                  component="td"
                  sx={{
                    ...cell,
                    textAlign: "right",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  <ResultCell state={st}>
                    {`Done · ${(p.dwell / 1000).toFixed(1)}s`}
                  </ResultCell>
                </Box>
              </Box>
            );
          })}
        </Box>
      </Box>
    </SectionCard>
  );
}
StepsPanel.propTypes = { phaseIdx: PropTypes.number };

const COLS = ["Sandbox", "Seeded", "Sign-in", "First request"];

function AppsPanel({ services, phaseIdx }) {
  return (
    <SectionCard
      title="Sandboxes"
      subtitle={`${services.length} app${services.length === 1 ? "" : "s"}, one sandbox each`}
    >
      <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
        <Box component="thead">
          <Box component="tr" sx={{ borderBottom: 1, borderColor: "divider" }}>
            <Box component="th" sx={{ ...head, textAlign: "left" }}>
              App
            </Box>
            {COLS.map((c) => (
              <Box
                component="th"
                key={c}
                sx={{ ...head, textAlign: "right", width: 130 }}
              >
                {c}
              </Box>
            ))}
          </Box>
        </Box>
        <Box component="tbody">
          {services.map((sId) => {
            const twin = twinById(sId);
            return (
              <Box
                component="tr"
                key={sId}
                sx={{ borderBottom: 1, borderColor: "divider" }}
              >
                <Box component="td" sx={{ ...cell, fontWeight: 500 }}>
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <TwinLogo twin={twin} width={16} />
                    <span>{twin?.name || sId}</span>
                  </Stack>
                </Box>
                {PHASES.map((p, i) => (
                  <Box
                    component="td"
                    key={p.key}
                    sx={{
                      ...cell,
                      textAlign: "right",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    <ResultCell state={stateOf(i, phaseIdx)}>
                      {resultFor(p.key, sId)}
                    </ResultCell>
                  </Box>
                ))}
              </Box>
            );
          })}
        </Box>
      </Box>
    </SectionCard>
  );
}
AppsPanel.propTypes = { services: PropTypes.array, phaseIdx: PropTypes.number };
