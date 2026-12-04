import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  IconButton,
  Link,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useSimStore } from "../store";
import { RELEASE_CHECKS, checksStateOf } from "../_mock/release";
import { finishBuildPatch } from "../_mock/quickBuild";
import SideDrawer from "../components/SideDrawer";
import { saveEnvChangesPatch } from "../_mock/versions";
import {
  IMAGE_CHECKS,
  IMAGE_REFUSALS,
  IMAGE_RUNTIMES,
  IMAGE_STAGES,
  NOT_READ,
  PRIVATE_SAMPLE_IMAGE,
  PII_ACTIONS,
  REFUSED_AT,
  SAMPLE_IMAGE,
  checkOutcomeOf,
  hasTagOnly,
  imageKnobOf,
  imageScenariosOf,
  inspectOutcomeOf,
  inspectionOf,
  isPinnedImage,
  noAccessLineOf,
  privateRegistryOf,
  rowsReadOf,
  shortImage,
  runtimeOf,
} from "../_mock/worldImage";

/*
  A world from your own image (T40): pin the image, inspect it in isolation,
  review what we found — tables, tools, personal data, relationships — then
  prove it resets and grades before it becomes a private release. One
  screen, each part opening as the one before it is done.
*/
const mono = { fontFamily: "ui-monospace, Menlo, monospace" };

const REVIEW_PARTS = [
  ["tables", "Tables"],
  ["tools", "Tools"],
  ["personal", "Personal data"],
  ["relations", "Relationships"],
];
/* "Tools, Personal data and Relationships" */
const listOf = (xs) =>
  xs.length < 2
    ? xs.join("")
    : `${xs.slice(0, -1).join(", ")} and ${xs.at(-1)}`;

function Part({ n, title, hint, done, children, action }) {
  return (
    <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{ px: 1.5, py: 1, borderBottom: 1, borderColor: "divider" }}
      >
        <Typography
          sx={{
            typography: "s2",
            color: done ? "status.success.fg" : "text.tertiary",
            width: 16,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {done ? "✓" : n}
        </Typography>
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {title}
          </Typography>
          {hint && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {hint}
            </Typography>
          )}
        </Box>
        {action}
      </Stack>
      <Box sx={{ px: 1.5, py: 1 }}>{children}</Box>
    </Box>
  );
}
Part.propTypes = {
  n: PropTypes.number,
  title: PropTypes.node,
  hint: PropTypes.node,
  done: PropTypes.bool,
  children: PropTypes.node,
  action: PropTypes.node,
};

const Line = ({ k, v, n }) => (
  <Stack direction="row" spacing={1.5} sx={{ py: 0.5 }}>
    <Typography sx={{ typography: "s2", ...mono, width: 210, flexShrink: 0 }}>
      {k}
    </Typography>
    <Typography sx={{ typography: "s2", color: "text.secondary", flex: 1 }}>
      {v}
    </Typography>
    {n != null && (
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {n}
      </Typography>
    )}
  </Stack>
);
Line.propTypes = { k: PropTypes.node, v: PropTypes.node, n: PropTypes.node };

const Reviewed = ({ checked, onChange }) => (
  <FormControlLabel
    sx={{ mr: 0, "& .MuiFormControlLabel-label": { typography: "s2" } }}
    control={
      <Checkbox
        size="small"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
      />
    }
    label="Looks right"
  />
);
Reviewed.propTypes = { checked: PropTypes.bool, onChange: PropTypes.func };

const STATUS_COLOR = {
  Passed: "status.success.fg",
  Failed: "status.danger.fg",
};

/* Inspection stages as one row of quiet tags: done, running, stopped, waiting. */
function Stages({ phase, stage }) {
  return (
    <Stack direction="row" flexWrap="wrap" sx={{ gap: 0.75, pt: 0.5 }}>
      {IMAGE_STAGES.slice(0, -1).map((label, i) => {
        const failed = phase === "refused" && i === stage;
        const done = phase === "done" || i < stage;
        const running = phase === "running" && i === stage;
        const color = failed
          ? "status.danger.fg"
          : done
            ? "status.success.fg"
            : running
              ? "text.primary"
              : "text.disabled";
        return (
          <Tag key={label} color={color}>
            {`${failed ? "✕" : done ? "✓" : running ? "…" : "○"} ${label}`}
          </Tag>
        );
      })}
    </Stack>
  );
}
Stages.propTypes = { phase: PropTypes.string, stage: PropTypes.number };

/* A small outlined tag: a state, an access kind, one item of a list. */
function Tag({ color = "text.secondary", children }) {
  return (
    <Box
      component="span"
      sx={{
        typography: "s3",
        color,
        px: 0.75,
        borderRadius: "4px",
        border: "1px solid",
        borderColor: "divider",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}
Tag.propTypes = { color: PropTypes.string, children: PropTypes.node };

/* Aligned table: header row, then one row per entry; numbers right-aligned. */
function Grid({ cols, rows }) {
  const template = cols.map((c) => c.w || "1fr").join(" ");
  return (
    <Box sx={{ display: "grid", gridTemplateColumns: template, columnGap: 1.5 }}>
      {cols.map((c) => (
        <Typography
          key={c.label}
          sx={{
            typography: "s3",
            color: "text.tertiary",
            textAlign: c.right ? "right" : "left",
            pb: 0.5,
            borderBottom: 1,
            borderColor: "divider",
          }}
        >
          {c.label}
        </Typography>
      ))}
      {rows.flatMap((r, ri) =>
        r.map((cell, ci) => (
          <Box
            // eslint-disable-next-line react/no-array-index-key
            key={`${ri}-${ci}`}
            sx={{
              typography: "s2",
              py: 0.5,
              minWidth: 0,
              textAlign: cols[ci].right ? "right" : "left",
              fontVariantNumeric: "tabular-nums",
              ...(cols[ci].mono && mono),
              ...(cols[ci].muted && { color: "text.secondary" }),
            }}
          >
            {cell}
          </Box>
        )),
      )}
    </Box>
  );
}
Grid.propTypes = { cols: PropTypes.array, rows: PropTypes.array };

/*
  Overview's "Inspect a new image": opens the same drawer over the pinned
  one. Publishing there makes a new release; the pinned one is never edited.
*/
export function ImageReinspect({ env }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        size="small"
        variant="outlined"
        onClick={() => setOpen(true)}
        sx={{
          color: "text.primary",
          borderColor: "divider",
          alignSelf: "center",
        }}
      >
        Inspect a new image
      </Button>
      <ImageWorldDrawer
        open={open}
        onClose={() => setOpen(false)}
        replaces={env}
      />
    </>
  );
}
ImageReinspect.propTypes = { env: PropTypes.object.isRequired };

export default function ImageWorldDrawer({ open, onClose, replaces = null }) {
  const [image, setImage] = useState(
    replaces?.builtFrom?.image
      ? ""
      : imageKnobOf(window.location.search) === "private"
        ? PRIVATE_SAMPLE_IMAGE
        : SAMPLE_IMAGE,
  );
  /* Mocked: read-only access saved for this registry. */
  const [access, setAccess] = useState(false);
  const [phase, setPhase] = useState("idle");
  const [stage, setStage] = useState(0);
  const [outcome, setOutcome] = useState(null);
  const [ok, setOk] = useState({});
  const [pii, setPii] = useState({});
  const [results, setResults] = useState({});
  const [published, setPublished] = useState(false);
  const { state, commit } = useSimStore();
  const navigate = useNavigate();
  const { search } = useLocation();
  const knob = imageKnobOf(search);
  const timers = useRef([]);
  const attempts = useRef({});
  const later = (fn, ms) => timers.current.push(setTimeout(fn, ms));
  useEffect(() => () => timers.current.forEach(clearTimeout), []);
  const runtime = runtimeOf(image);
  const runtimeLabel = runtime
    ? IMAGE_RUNTIMES.find((r) => r.id === runtime)?.label
    : null;
  const found = phase === "done" ? inspectionOf() : null;
  const pinned = isPinnedImage(image);
  const privateRegistry = privateRegistryOf(image);
  /* What's still to review, by name, so the next step is never a guess. */
  const left = REVIEW_PARTS.filter(([k]) => !ok[k]).map(([, l]) => l);
  const reviewed = left.length === 0;
  const leftLine = `Tick Looks right on ${listOf(left)}`;
  const resetFrom = (next) => {
    timers.current.forEach(clearTimeout);
    timers.current = [];
    setPhase(next);
    setOutcome(null);
    setOk({});
    setResults({});
  };
  /* Staged: each line takes a moment; a refusal stops at its own stage. */
  const inspectImage = () => {
    resetFrom("running");
    setStage(0);
    const result = inspectOutcomeOf(image, runtime, knob);
    if (privateRegistry && !access) {
      setStage(0);
      later(() => {
        setOutcome("no_access");
        setPhase("refused");
      }, 700);
      return;
    }
    const stopAt =
      result === "done" ? IMAGE_STAGES.length - 1 : REFUSED_AT[result];
    const advance = (at) => {
      if (at < stopAt) {
        setStage(at + 1);
        later(() => advance(at + 1), 700);
      } else if (result === "done") setPhase("done");
      else {
        setOutcome(result);
        setPhase("refused");
      }
    };
    later(() => advance(0), 700);
  };
  const allPassed = IMAGE_CHECKS.every(
    (c) => results[c.id]?.status === "passed",
  );
  const running = IMAGE_CHECKS.some((c) => results[c.id]?.status === "running");
  /* One by one from check `from`; a failure stops the run there. */
  const runChecks = (from = 0) => {
    setResults((r) => {
      const keep = {};
      IMAGE_CHECKS.slice(0, from).forEach((c) => (keep[c.id] = r[c.id]));
      return keep;
    });
    const step = (i) => {
      if (i >= IMAGE_CHECKS.length) return;
      const c = IMAGE_CHECKS[i];
      setResults((r) => ({ ...r, [c.id]: { status: "running" } }));
      later(() => {
        const n = attempts.current[c.id] || 0;
        attempts.current[c.id] = n + 1;
        const res = checkOutcomeOf(c.id, knob, n);
        setResults((r) => ({ ...r, [c.id]: res }));
        if (res.status === "passed") step(i + 1);
      }, 600);
    };
    step(from);
  };
  /* Publishing makes the private environment — saved as v1, since its
     checks just passed — and opens it. */
  const publish = () => {
    const now = new Date().toISOString();
    const id = `env-image-${Date.now().toString(36)}`;
    const repo = image.split("@")[0];
    const short = repo.split("/").pop().replace(/[-_]+/g, " ");
    /* The pinned release is never edited: a new image is a new release. */
    if (replaces) {
      const es = state.byEnv?.[replaces.id];
      commit({
        type: "patchEnvironment",
        envId: replaces.id,
        patch: {
          builtFrom: {
            ...replaces.builtFrom,
            image,
            runtime,
            personalData: pii,
            inspectedAt: now,
          },
        },
      });
      commit({
        type: "patchEnvState",
        envId: replaces.id,
        patch: saveEnvChangesPatch(replaces, es, {
          note: `Inspected a new image, ${shortImage(image)}.`,
        }),
      });
      setPublished(true);
      onClose();
      return;
    }
    const env = {
      id,
      agentType: null,
      name: `${short.charAt(0).toUpperCase()}${short.slice(1)} world`,
      surface: "chat",
      domain: "custom",
      tagline: "From your container image",
      description: `Built from ${repo}, pinned by digest, on ${runtimeLabel}.`,
      difficulty: "Balanced",
      popularity: 1,
      custom: true,
      builtFrom: {
        kind: "image",
        image,
        runtime,
        personalData: pii,
        inspectedAt: now,
        releaseStep: true,
      },
      seed: {
        tables: found.tables.map((t) => ({
          name: t.name,
          rows: t.rows,
          note: `${t.columns} columns`,
        })),
      },
      tools: found.tools.map((t) => ({ name: t.name, desc: t.effect })),
      actors: [],
      rules: [],
      buildStatus: "building",
      releaseSavedAt: now,
      starterScenarios: imageScenariosOf(id),
    };
    env.builtFrom.scenarioCount = env.starterScenarios.length;
    /* Its v1 and scenarios, the way any finished build records them. */
    const fin = finishBuildPatch(env, {});
    commit({
      type: "adoptEnvironment",
      env: { ...env, ...fin.envPatch },
      now,
    });
    commit({
      type: "patchEnvState",
      envId: id,
      patch: {
        ...fin.statePatch,
        releaseChecks: {
          version: checksStateOf(env, {}).version,
          at: now,
          results: Object.fromEntries(
            RELEASE_CHECKS.map((c) => [c.id, "passed"]),
          ),
        },
      },
    });
    setPublished(true);
    onClose();
    navigate(paths.dashboard.simulate.environmentDetail(id));
  };
  const imageError = !image.trim()
    ? null
    : pinned
      ? null
      : hasTagOnly(image)
        ? "Pin by digest, not tag"
        : "Use name@sha256:…";

  return (
    <SideDrawer open={open} onClose={onClose} width={720}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              {replaces ? "Inspect a new image" : "World from your image"}
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              Supported runtimes only
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Stack
          spacing={1.5}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          <Part
            n={1}
            title="The image"
            hint="Isolated sandbox · no network · read-only"
            done={phase === "done"}
            action={
              <Button
                size="small"
                variant="outlined"
                disabled={!pinned || phase === "running"}
                onClick={inspectImage}
                startIcon={<Iconify icon="solar:magnifer-linear" width={16} />}
                sx={{ color: "text.primary", borderColor: "divider" }}
              >
                {phase === "done" || phase === "refused"
                  ? "Inspect again"
                  : "Inspect image"}
              </Button>
            }
          >
            <Stack spacing={1.25} sx={{ py: 0.5 }}>
              <TextField
                size="small"
                label="Image"
                value={image}
                onChange={(e) => {
                  setImage(e.target.value);
                  resetFrom("idle");
                }}
                error={!!imageError}
                helperText={imageError || " "}
                InputProps={{ sx: { ...mono, typography: "s2" } }}
                fullWidth
              />
              <Line
                k="Registry access"
                v={
                  !privateRegistry ? (
                    "Public"
                  ) : access ? (
                    <>
                      {"Private · access saved "}
                      <Link
                        component="button"
                        type="button"
                        onClick={() => setAccess(false)}
                        sx={{ typography: "s2", color: "text.secondary" }}
                      >
                        Remove
                      </Link>
                    </>
                  ) : (
                    <>
                      {"Private · "}
                      <Link
                        component={RouterLink}
                        to={paths.dashboard.settings.integrations}
                        target="_blank"
                        sx={{ typography: "s2" }}
                      >
                        Add registry
                      </Link>
                      {" "}
                      <Link
                        component="button"
                        type="button"
                        onClick={() => setAccess(true)}
                        sx={{ typography: "s2", color: "text.secondary" }}
                      >
                        I&apos;ve added it
                      </Link>
                    </>
                  )
                }
              />
              <Line
                k="Runtime"
                /* Only what the inspection actually reached: the runtime is
                   read at "Reading schema and API" (stage 2), never guessed
                   from the image name. */
                v={
                  !pinned
                    ? "Pin the image first"
                    : phase === "idle"
                      ? "After inspection"
                      : outcome === "unsupported_runtime"
                        ? "Unsupported"
                        : phase === "done" || (phase === "running" && stage >= 2)
                          ? runtimeLabel || "Unsupported"
                          : phase === "refused"
                            ? "Not read"
                            : "Reading…"
                }
              />
              {phase !== "idle" && <Stages phase={phase} stage={stage} />}
              {phase === "refused" && (
                <Typography
                  role="alert"
                  sx={{ typography: "s2", color: "status.danger.fg" }}
                >
                  {outcome === "no_access"
                    ? noAccessLineOf(privateRegistry)
                    : IMAGE_REFUSALS[outcome]}
                </Typography>
              )}
            </Stack>
          </Part>

          {found && (
            <>
              <Part
                n={2}
                title={`Tables (${found.tables.length})`}
                hint="Schema we read"
                done={!!ok.tables}
                action={
                  <Reviewed
                    checked={!!ok.tables}
                    onChange={(v) => setOk((o) => ({ ...o, tables: v }))}
                  />
                }
              >
                <Grid
                  cols={[
                    { label: "Table", mono: true },
                    { label: "Columns", w: "80px", right: true, muted: true },
                    { label: "Rows", w: "90px", right: true, muted: true },
                  ]}
                  rows={found.tables.map((t) => [
                    t.name,
                    t.columns,
                    t.rows.toLocaleString(),
                  ])}
                />
              </Part>
              <Part
                n={3}
                title={`Tools (${found.tools.length})`}
                hint="API effects on the world"
                done={!!ok.tools}
                action={
                  <Reviewed
                    checked={!!ok.tools}
                    onChange={(v) => setOk((o) => ({ ...o, tools: v }))}
                  />
                }
              >
                <Grid
                  cols={[
                    { label: "Tool", mono: true },
                    { label: "Effect", w: "64px" },
                    { label: "On", w: "150px", muted: true },
                  ]}
                  rows={found.tools.map((t) => [
                    t.name,
                    <Tag
                      key="a"
                      color={
                        t.access === "write"
                          ? "status.warning.fg"
                          : "text.secondary"
                      }
                    >
                      {t.access === "write" ? "Write" : "Read"}
                    </Tag>,
                    t.target,
                  ])}
                />
              </Part>
              <Part
                n={4}
                title={`Personal data (${found.personal.length} columns)`}
                hint="Image values never reach the world"
                done={!!ok.personal}
                action={
                  <Reviewed
                    checked={!!ok.personal}
                    onChange={(v) => setOk((o) => ({ ...o, personal: v }))}
                  />
                }
              >
                {found.personal.map((p) => (
                  <Stack
                    key={p.column}
                    direction="row"
                    alignItems="center"
                    spacing={1.5}
                    sx={{ py: 0.5 }}
                  >
                    <Typography
                      sx={{
                        typography: "s2",
                        ...mono,
                        width: 210,
                        flexShrink: 0,
                      }}
                    >
                      {p.column}
                    </Typography>
                    <Typography
                      sx={{
                        typography: "s2",
                        color: "text.secondary",
                        flex: 1,
                      }}
                    >
                      {p.kind}
                    </Typography>
                    <TextField
                      select
                      size="small"
                      value={pii[p.column] || "generate"}
                      onChange={(e) =>
                        setPii((x) => ({ ...x, [p.column]: e.target.value }))
                      }
                      sx={{ width: 240 }}
                    >
                      {PII_ACTIONS.map((a) => (
                        <MenuItem key={a.id} value={a.id}>
                          {a.label}
                        </MenuItem>
                      ))}
                    </TextField>
                  </Stack>
                ))}
              </Part>
              <Part
                n={5}
                title={`Relationships (${found.relations.length})`}
                hint="Kept in generated data"
                done={!!ok.relations}
                action={
                  <Reviewed
                    checked={!!ok.relations}
                    onChange={(v) => setOk((o) => ({ ...o, relations: v }))}
                  />
                }
              >
                <Grid
                  cols={[
                    { label: "From", mono: true },
                    { label: "To", mono: true, muted: true },
                  ]}
                  rows={found.relations.map((r) => [r.from, `→ ${r.to}`])}
                />
              </Part>
              <Part
                n={6}
                title="Not read"
                hint="Outside this review"
                done={false}
              >
                <Line k="Rows" v={rowsReadOf(runtime)} />
                <Stack
                  direction="row"
                  flexWrap="wrap"
                  sx={{ gap: 0.75, pt: 0.75 }}
                >
                  {NOT_READ.map((x) => (
                    <Tag key={x}>{x}</Tag>
                  ))}
                </Stack>
              </Part>
              <Part
                n={7}
                title="Prove it resets and grades"
                hint={`${IMAGE_CHECKS.filter((c) => results[c.id]?.status === "passed").length} of ${IMAGE_CHECKS.length} passed`}
                done={allPassed}
                action={
                  <Tooltip arrow title={reviewed ? "" : leftLine}>
                    <span>
                      <Button
                        size="small"
                        variant="outlined"
                        disabled={!reviewed || running}
                        onClick={() => runChecks(0)}
                        startIcon={
                          <Iconify icon="solar:play-linear" width={16} />
                        }
                        sx={{ color: "text.primary", borderColor: "divider" }}
                      >
                        {allPassed ? "Run again" : "Run checks"}
                      </Button>
                    </span>
                  </Tooltip>
                }
              >
                {IMAGE_CHECKS.map((c, i) => {
                  const r = results[c.id];
                  const label =
                    r?.status === "passed"
                      ? "Passed"
                      : r?.status === "failed"
                        ? "Failed"
                        : r?.status === "running"
                          ? "Running"
                          : "Not run";
                  return (
                    <Box key={c.id} sx={{ py: 0.5 }}>
                      <Stack direction="row" alignItems="center" spacing={1.25}>
                        <Typography
                          sx={{
                            typography: "s2",
                            width: 64,
                            flexShrink: 0,
                            color: STATUS_COLOR[label] || "text.tertiary",
                          }}
                        >
                          {label}
                        </Typography>
                        <Typography sx={{ typography: "s2", flex: 1 }}>
                          {c.label}
                        </Typography>
                        {r?.status === "failed" && r.reason && (
                          <Typography
                            sx={{ typography: "s3", color: "status.danger.fg" }}
                          >
                            {r.reason}
                          </Typography>
                        )}
                        {r?.status === "failed" && (
                          <Button
                            size="small"
                            variant="text"
                            color="inherit"
                            disabled={running}
                            onClick={() => runChecks(i)}
                          >
                            Run again
                          </Button>
                        )}
                      </Stack>
                      {r?.status === "failed" && r.log && (
                        <Box
                          component="pre"
                          sx={{
                            m: 0,
                            mt: 0.5,
                            ml: "76px",
                            p: 1,
                            borderRadius: 1,
                            bgcolor: "background.neutral",
                            typography: "s3",
                            ...mono,
                            whiteSpace: "pre-wrap",
                            overflow: "auto",
                          }}
                        >
                          {r.log.join("\n")}
                        </Box>
                      )}
                    </Box>
                  );
                })}
              </Part>
            </>
          )}
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            pl: 2.5,
            pr: 9,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
          >
            {published
              ? "Private · this workspace only"
              : allPassed
                ? "Ready · this workspace only"
                : found && !reviewed
                  ? `Reviewed ${REVIEW_PARTS.length - left.length}/${REVIEW_PARTS.length}`
                  : IMAGE_CHECKS.some((c) => results[c.id]?.status === "failed")
                    ? "Check failed · see log"
                    : found
                      ? "Run the checks"
                      : ""}
          </Typography>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!allPassed || published}
            onClick={publish}
          >
            {published
              ? "Published"
              : replaces
                ? "Publish as new release"
                : "Publish private release"}
          </Button>
        </Stack>
      </Box>
    </SideDrawer>
  );
}
ImageWorldDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  /* The environment whose pinned image this replaces, as a new release. */
  replaces: PropTypes.object,
};
