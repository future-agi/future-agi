import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Stack,
  Typography,
  Button,
  Checkbox,
  Collapse,
  IconButton,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { SectionCard } from "../../components/primitives";
import { replayScenarioOf, asProposal } from "../../_mock/scenarioSources";
import {
  QUEUE_FROM,
  TRACE_GOALS,
  draftingCostOf,
  isVoiceEnv,
  productionSessionsOf,
  productionTracesOf,
  rangeOf,
  traceDraftsOf,
  traceProjectOf,
} from "../../_mock/traceImport";
import {
  observeSelectionOf,
  selectionTracesOf,
} from "../../_mock/observeSelection";
import { ensureTag, groupPatch } from "../../_mock/scenarioOrg";
import {
  EVIDENCE_KINDS,
  parseDataset,
  parseTranscript,
} from "../../_mock/evidenceSources";
import { useConnectedAgents, useEnvState, useSimStore } from "../../store";
import { envAgentKey } from "../../_mock/agentRegistry";
import { observeProjectOf } from "../../agents/observeProject";
import { TextLink } from "../../agents/connect/connectBits";
import { relativeTime } from "../../_mock/scenarioProvenance";
import { PersonalDataTag } from "./ScenarioStateBits";
import ObserveTraceTable from "./ObserveTraceTable";
import DraftSettings from "./DraftSettings";
import { PanelFooter } from "./ImportPanelBits";
import { applyDraftSettings } from "../../_mock/draftSettingsApply";
import { FAKE_CLOSE, FAKE_OPEN } from "../../_mock/rsiModel";
import { clickable, focusRing } from "../../components/clickable";

const CHECKBOX_SX = {
  p: 0.5,
  color: "text.disabled",
  "&.Mui-checked": { color: "text.primary" },
};
const MONO = "ui-monospace, Menlo, monospace";
const fmtDuration = (s) =>
  `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

/**
 * Production traces to scenarios (roadmap traces.md, Week 2), in two steps.
 * Pick: exact traces from the agent's Observe project — each with its trace
 * ID, agent version, outcome and the evidence it lacks, as columns; "select all
 * matching" is its own counted choice. Freeze: the picked IDs are fixed (new
 * traces or a changed filter don't change the import), then what the new
 * scenarios should represent and where they go. Drafts then wait for review.
 */
export default function ProductionReplayImport({
  mode = "observe",
  footer = null,
  fileKind = null,
  env,
  envState,
  onAdd,
  selected,
}) {
  /* Two of Add scenarios' sources. "observe": From Observe — the agent's
     Observe traces, or exactly what Observe's "Create environment test"
     handed over (?from=observe). "files": an uploaded transcript (From a
     transcript) or a CSV/JSON file (From a dataset → Upload CSV or JSON),
     one per tile via `fileKind`. What the drafts are (Drafted as) and their
     tags are set in the review. An issue's traces come through From an
     Error Feed issue, and failed simulations through From failing cases. */
  const [searchParams] = useSearchParams();
  const kinds =
    mode === "files"
      ? fileKind
        ? [fileKind]
        : ["transcript", "dataset"]
      : ["observe"];
  const [src, setSrc] = useState(kinds[0]);
  /* Observe lists traces and sessions; either can be picked here too. */
  const [listUnit, setListUnit] = useState("traces");
  const fileRef = useRef(null);
  const navigate = useNavigate();
  /* The exact sessions, traces or calls picked in Observe — they open frozen,
     so nothing is picked twice from another list (evidence.md, step 1). */
  const sel = useMemo(
    () => (mode === "observe" ? observeSelectionOf(searchParams) : null),
    [mode, searchParams],
  );
  /* A voice agent's call is one trace; a chat agent has traces (turns) and
     sessions (conversations). */
  const voice = isVoiceEnv(env);
  const selTraces = useMemo(
    () =>
      selectionTracesOf(
        sel,
        sel?.kind === "sessions"
          ? productionSessionsOf(env, envState)
          : productionTracesOf(env, envState),
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [sel, env?.id],
  );
  const traces = useMemo(() => {
    if (src === "observe")
      return sel
        ? selTraces
        : listUnit === "sessions" && !voice
          ? productionSessionsOf(env, envState)
          : productionTracesOf(env, envState);
    return (envState?.evidenceUploads || []).filter(
      (u) => u.sourceKind === src,
    );
  }, [src, env, envState, sel, selTraces, listUnit, voice]);
  /* What one row is: a chat turn's trace, a session, or a voice call. */
  const rowKind =
    src !== "observe"
      ? "file"
      : (sel ? sel.kind === "sessions" : listUnit === "sessions" && !voice)
        ? "session"
        : voice
          ? "call"
          : "turn";
  const noun =
    rowKind === "session"
      ? "session"
      : rowKind === "call" && !sel
        ? "call"
        : EVIDENCE_KINDS[src].noun;
  const { state: simState } = useSimStore();
  /* The tested agent's tracing project, as linked now — a project linked
     after the environment was built counts too. */
  const { agents: connected } = useConnectedAgents();
  const agentProject = useMemo(() => {
    const a = envState?.agent;
    if (!a) return null;
    const rec = connected.find((x) => x.key === envAgentKey(a, env?.id));
    return rec
      ? observeProjectOf(rec, simState, connected)?.name || null
      : null;
  }, [envState?.agent, connected, simState, env?.id]);
  const project = sel?.project || agentProject || traceProjectOf(env, envState);
  const unit = sel?.kind || listUnit;
  /* What each becomes as a replay, already scrubbed — the only form shown. */
  const drafts = useMemo(
    () => new Map(traces.map((c) => [c.id, replayScenarioOf(c, env)])),
    [traces, env],
  );
  const alreadyIn = useMemo(
    () => new Set((selected || []).map((s) => s.id)),
    [selected],
  );
  /* Whether a trace already became a scenario — under any of the ids an
     import gives its drafts (replay, reproduce::, preserve::, its
     variations, a pattern it's part of): "drafted" while it waits in
     review, "added" once it's in the suite. */
  const traceStateOf = useMemo(() => {
    const byId = new Map(
      (selected || []).map((s) => [s.id, s.proposed ? "drafted" : "added"]),
    );
    const rank = { added: 2, drafted: 1 };
    const best = (a, b) => ((rank[b] || 0) > (rank[a] || 0) ? b : a);
    return (c) => {
      const replayId = drafts.get(c.id)?.id;
      let state = null;
      [replayId, `reproduce::${c.id}`, `preserve::${c.id}`].forEach((id) => {
        if (id && byId.has(id)) state = best(state, byId.get(id));
      });
      byId.forEach((st, id) => {
        if (
          (replayId && id.startsWith(`${replayId}::variant-`)) ||
          (id.startsWith("pattern::") &&
            id.slice("pattern::".length).split("+").includes(c.id))
        )
          state = best(state, st);
      });
      return state;
    };
  }, [selected, drafts]);
  const [picked, setPicked] = useState({});
  /* Picked here or handed over from Observe, an import ends in the shared
     Draft settings step (the real build, PR #5137). */
  const [step, setStep] = useState(sel ? "settings" : "pick");
  const [frozen, setFrozen] = useState(() => selTraces.map((t) => t.id));
  /* What the new scenarios are — one or more kinds at once (Chintan,
     25 Nov); the first is the lead for the command line and old drafts. */
  const [goals, setGoals] = useState(["reproduce"]);
  const [group, setGroup] = useState("");
  const [tags, setTags] = useState("");
  const { patch } = useEnvState(env?.id);
  const onUpload = async (e) => {
    const files = Array.from(e.target.files || []);
    e.target.value = "";
    const read = await Promise.all(
      files.map((f) => f.text().then((t) => [f.name, t])),
    );
    const items = read.flatMap(([name, text], i) =>
      src === "transcript"
        ? [
            parseTranscript(
              text,
              name,
              (envState?.evidenceUploads || []).length + i + 1,
            ),
          ].filter(Boolean)
        : parseDataset(text, name),
    );
    if (items.length)
      patch({
        evidenceUploads: [...(envState?.evidenceUploads || []), ...items],
      });
  };
  /* A large import's queue: { importId, rows, done, running }. */
  const [queue, setQueue] = useState(null);
  useEffect(() => {
    if (!queue?.running) return undefined;
    if (queue.done >= queue.rows.length) {
      setQueue((q) => ({ ...q, running: false }));
      return undefined;
    }
    const t = setTimeout(
      () => setQueue((q) => (q?.running ? { ...q, done: q.done + 1 } : q)),
      450,
    );
    return () => clearTimeout(t);
  }, [queue]);
  /* Draft imports: a frozen selection saved to finish later. */
  const allDrafts = envState?.traceImportDrafts || [];
  /* Each source lists only its own saved drafts (older ones are Observe's). */
  const drafts0 = allDrafts.filter((d) => kinds.includes(d.src || "observe"));
  const [draftId, setDraftId] = useState(null);
  const resumeDraft = (d) => {
    setDraftId(d.id);
    if (d.src && kinds.includes(d.src)) setSrc(d.src);
    setFrozen(d.frozen);
    setGoals(d.goals || [d.goal]);
    setGroup(d.group || "");
    setTags(d.tags || "");
    setStep("settings");
  };
  const dropDraft = (id = draftId) => {
    if (!id) return;
    patch({ traceImportDrafts: allDrafts.filter((d) => d.id !== id) });
    setDraftId(null);
  };
  const chosen = traces.filter((c) => picked[c.id]);
  const frozenTraces = traces.filter((t) => frozen.includes(t.id));
  /* Every chosen kind's drafts, one copy each (a passed trace under
     Reproduce and under Keep a success is the same regression). */
  const draftsFor = (importInfo, list = frozenTraces, gs = goals) => {
    const seen = new Set();
    return gs
      .flatMap((g) => traceDraftsOf(list, g, env, importInfo))
      .filter((r) => (seen.has(r.id) ? false : seen.add(r.id)));
  };

  /* Picked here, the drafts are made straight away as "Reproduce the
     failure" (a passed one is kept as a regression); the review changes
     what they are. */
  const create = (list = frozenTraces, gs = goals, settings = null) => {
    const frozenTraces = list;
    const importInfo = {
      sourceKind: src === "observe" && unit === "calls" ? "simCall" : src,
      unit: src === "observe" ? unit : undefined,
      id: `imp_${Date.now().toString(36)}`,
      at: new Date().toISOString(),
      project,
      range: rangeOf(frozenTraces),
      ids: frozenTraces.map((t) => t.traceId),
      goals: gs,
      /* What Observe handed over travels with the drafts, so each one's
         review reads the evidence of exactly what was picked. */
      ...(sel && {
        sources: frozenTraces.map(
          ({
            id,
            traceId,
            outcome,
            at,
            evidence,
            agentVersion,
            spans,
            unit: u,
          }) => ({
            id,
            traceId,
            outcome,
            at,
            evidence,
            agentVersion,
            spans,
            unit: u,
          }),
        ),
      }),
    };
    /* A dataset row's expected behaviour is the draft's claim to review. */
    const expectedOf = new Map(
      frozenTraces
        .filter((t) => t.expected)
        .map((t) => [t.traceId, t.expected]),
    );
    /* The picked traces stay with the import, so its review can redraft
       them as something else (Drafted as). The newest 12 imports are kept. */
    patch({
      importTraces: {
        ...Object.fromEntries(
          Object.entries(envState?.importTraces || {}).slice(-11),
        ),
        [importInfo.id]: frozenTraces,
      },
    });
    let rows = draftsFor(importInfo, frozenTraces, gs)
      .filter((r) => !alreadyIn.has(r.id))
      .map((r) => {
        const e = expectedOf.get(r.traceImport?.sourceIds?.[0]);
        return e ? { ...r, expected: e } : r;
      });
    /* Starting data, suite and tags from Draft settings. */
    if (settings) {
      const applied = applyDraftSettings(rows, settings, envState);
      if (applied.patch) patch(applied.patch);
      rows = applied.rows;
    }
    /* A large selection drafts as a queue — progress, cost, cancel. */
    if (frozenTraces.length >= QUEUE_FROM)
      return setQueue({
        importId: importInfo.id,
        rows,
        done: 0,
        running: true,
      });
    return finish(rows);
  };
  /* Add the drafted rows, with the chosen tags and group. */
  const finish = (rows) => {
    dropDraft();
    /* Tags and the group are organisation: set now, kept when the drafts are approved. */
    const names = tags
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);
    let es = envState;
    const tagIds = [];
    names.forEach((n) => {
      const { tag, tags: all } = ensureTag(es, n);
      es = { ...es, scenarioTags: all };
      tagIds.push(tag.id);
    });
    const org = {
      ...(names.length && { scenarioTags: es.scenarioTags }),
      ...(group.trim() &&
        groupPatch(
          envState,
          rows.map((r) => r.id),
          group.trim(),
        )),
    };
    if (Object.keys(org).length) patch(org);
    onAdd(
      rows.map((r) =>
        asProposal(
          tagIds.length ? { ...r, tagIds } : r,
          src === "observe"
            ? unit === "calls"
              ? "simulation"
              : "production"
            : {
                transcript: "transcript",
                dataset: "dataset-import",
              }[src],
        ),
      ),
    );
  };

  if (queue) {
    const total = queue.rows.length;
    const cost = draftingCostOf(total);
    const finished = queue.done >= total;
    return (
      <SectionCard
        sx={{ flex: 1, display: "flex", flexDirection: "column", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {finished
              ? `${total} drafts ready`
              : queue.running
                ? `Drafting ${queue.done + 1} of ${total}…`
                : `Cancelled — ${queue.done} of ${total} drafted`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {`Import ${queue.importId} · ≈ ${cost.low}–${cost.high} credits for drafting · completed drafts are kept if you cancel`}
          </Typography>
        </Box>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
          {queue.rows.map((r, i) => (
            <Stack
              key={r.id}
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                px: 2.5,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                noWrap
                sx={{ typography: "s2", flex: 1, minWidth: 0 }}
              >
                {r.title}
              </Typography>
              <Typography
                sx={{
                  typography: "s3",
                  color: i < queue.done ? "text.secondary" : "text.tertiary",
                  flexShrink: 0,
                }}
              >
                {i < queue.done
                  ? "Drafted"
                  : i === queue.done && queue.running
                    ? "Drafting…"
                    : queue.running
                      ? "Queued"
                      : "Not drafted"}
              </Typography>
            </Stack>
          ))}
        </Box>
        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          {queue.running && (
            <Button
              size="small"
              onClick={() => setQueue((q) => ({ ...q, running: false }))}
              sx={{ color: "text.secondary" }}
            >
              Cancel
            </Button>
          )}
          {!queue.running && !finished && (
            <Button
              variant="outlined"
              size="small"
              onClick={() => setQueue((q) => ({ ...q, running: true }))}
              sx={{ color: "text.primary" }}
            >
              {`Retry the ${total - queue.done} left`}
            </Button>
          )}
          {!queue.running && (
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!queue.done}
              onClick={() => finish(queue.rows.slice(0, queue.done))}
            >
              {`Add the ${queue.done} drafted for review`}
            </Button>
          )}
        </Stack>
      </SectionCard>
    );
  }

  if (step === "settings") {
    const allPassed =
      frozenTraces.length > 0 &&
      frozenTraces.every((t) => t.outcome === "passed");
    return (
      <SectionCard
        sx={{ flex: 1, display: "flex", flexDirection: "column", minHeight: 0 }}
      >
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
          <DraftSettings
            env={env}
            kind={
              src !== "observe"
                ? src
                : unit === "sessions"
                  ? "session"
                  : unit === "calls" || (voice && !sel)
                    ? "call"
                    : "trace"
            }
            picks={{
              count: frozenTraces.length,
              ids: frozenTraces.map((t) => t.traceId),
              projectName: project,
              simulated: unit === "calls",
              everyMatching: !!sel?.all,
              defaultGoal: allPassed ? "preserve" : "reproduce",
            }}
            onBack={() => (sel ? navigate(-1) : setStep("pick"))}
            onCreate={({ goal: g, ...settings }) =>
              create(frozenTraces, [g], settings)
            }
            footer={footer}
          />
        </Box>
      </SectionCard>
    );
  }

  return (
    <SectionCard
      sx={{ flex: 1, display: "flex", flexDirection: "column", minHeight: 0 }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 2.5,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {src === "observe"
              ? "From production"
              : src === "transcript"
                ? "From a transcript"
                : "Upload CSV or JSON"}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {src === "observe"
              ? `${project || "The agent's Observe traces"} · ${rangeOf(traces)} · personal data already replaced`
              : src === "transcript"
                ? "Upload transcripts with Customer: / Agent: lines — personal data is replaced at review"
                : "Upload CSV or JSON with a prompt column (and expected, if you have it) — a row isn't a whole conversation"}
          </Typography>
          <Stack
            direction="row"
            spacing={0.5}
            alignItems="center"
            sx={{
              mt:
                kinds.length > 1 || src !== "observe" || (!sel && !voice)
                  ? 0.75
                  : 0,
              flexWrap: "wrap",
            }}
          >
            {src === "observe" &&
              !sel &&
              !voice &&
              [
                ["traces", "Traces"],
                ["sessions", "Sessions"],
              ].map(([id, label]) => (
                <Button
                  variant="outlined"
                  key={id}
                  size="small"
                  aria-pressed={listUnit === id}
                  onClick={() => {
                    setListUnit(id);
                    setPicked({});
                  }}
                  sx={{
                    px: 1,
                    minWidth: 0,
                    height: 24,
                    typography: "s3",
                    color: listUnit === id ? "text.primary" : "text.secondary",
                    bgcolor:
                      listUnit === id ? "action.selected" : "transparent",
                  }}
                >
                  {label}
                </Button>
              ))}
            {kinds.length > 1 &&
              kinds
                .map((id) => [id, EVIDENCE_KINDS[id]])
                .map(([id, k]) => (
                  <Button
                    variant="outlined"
                    key={id}
                    size="small"
                    onClick={() => {
                      setSrc(id);
                      setPicked({});
                    }}
                    sx={{
                      px: 1,
                      minWidth: 0,
                      height: 24,
                      typography: "s3",
                      color: src === id ? "text.primary" : "text.secondary",
                      bgcolor: src === id ? "action.selected" : "transparent",
                    }}
                  >
                    {k.label}
                  </Button>
                ))}
            {(src === "transcript" || src === "dataset") && (
              <>
                <input
                  ref={fileRef}
                  hidden
                  multiple
                  type="file"
                  accept={
                    src === "transcript" ? ".txt,.md,.json" : ".csv,.json"
                  }
                  onChange={onUpload}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => fileRef.current?.click()}
                  startIcon={
                    <Iconify
                      icon="solar:upload-minimalistic-linear"
                      width={14}
                    />
                  }
                  sx={{
                    height: 24,
                    color: "text.primary",
                    borderColor: "divider",
                  }}
                >
                  Upload
                </Button>
              </>
            )}
          </Stack>
        </Box>
        <PanelFooter slot={footer}>
          <Button
            variant="contained"
            color="primary"
            size="small"
            disabled={chosen.length === 0}
            onClick={() => {
              setFrozen(chosen.map((c) => c.id));
              setStep("settings");
            }}
          >
            {chosen.length
              ? `Continue with ${chosen.length} ${noun}${chosen.length === 1 ? "" : "s"}`
              : `Pick ${noun}s`}
          </Button>
        </PanelFooter>
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        sx={{
          px: 2.5,
          py: 0.875,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          {chosen.length
            ? `${chosen.length} of ${traces.length} picked`
            : `${traces.length} ${noun}${traces.length === 1 ? "" : "s"}${src === "observe" ? " in this range" : ""}`}
        </Typography>
        {traces.length > 0 &&
          (traces.every((c) => picked[c.id]) ? (
            <Typography sx={{ typography: "s3", color: "text.disabled" }}>
              {`All ${traces.length} picked`}
            </Typography>
          ) : (
            <TextLink
              onClick={() =>
                setPicked(Object.fromEntries(traces.map((c) => [c.id, true])))
              }
            >
              {`Select all ${traces.length} matching`}
            </TextLink>
          ))}
      </Stack>
      {traces.length > 0 && src !== "observe" && <RowHeader kind={rowKind} />}
      {/* Saved draft imports — finish them later. */}
      {drafts0.length > 0 && (
        <Box
          sx={{
            px: 2.5,
            py: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: "text.tertiary",
              mb: 0.25,
            }}
          >
            Draft imports
          </Typography>
          {drafts0.map((d) => (
            <Stack
              key={d.id}
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{ py: 0.25 }}
            >
              <Typography
                noWrap
                sx={{ typography: "s2", flex: 1, minWidth: 0 }}
              >
                <Box component="span" sx={{ fontFamily: MONO }}>
                  {d.traceIds.join(", ")}
                </Box>
                {` · ${TRACE_GOALS.find((g) => g.id === d.goal)?.label.toLowerCase() || d.goal} · saved ${relativeTime(d.at)}`}
              </Typography>
              <TextLink onClick={() => resumeDraft(d)}>Resume</TextLink>
              <TextLink onClick={() => dropDraft(d.id)}>Discard</TextLink>
            </Stack>
          ))}
        </Box>
      )}
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
        {traces.length === 0 && (
          <Typography
            sx={{
              typography: "s2",
              color: "text.tertiary",
              px: 2.5,
              py: 4,
              textAlign: "center",
            }}
          >
            {src === "observe"
              ? `No ${noun}s from this agent yet.`
              : src === "transcript"
                ? "No transcripts yet — upload a .txt, .md or .json file."
                : "No files yet — upload a .csv or .json file."}
          </Typography>
        )}
        {src === "observe" && traces.length > 0 && (
          <ObserveTraceTable
            kind={
              rowKind === "session"
                ? "session"
                : rowKind === "call"
                  ? "call"
                  : "turn"
            }
            convs={traces}
            stateOf={traceStateOf}
            picked={picked}
            onPick={setPicked}
            renderDetail={(c) => (
              <ConversationDetail
                kind={rowKind}
                conv={c}
                draft={drafts.get(c.id)}
              />
            )}
          />
        )}
        {src !== "observe" &&
          traces.map((c) => (
            <ConversationRow
              key={c.id}
              kind={rowKind}
              conv={c}
              draft={drafts.get(c.id)}
              added={traceStateOf(c)}
              picked={!!picked[c.id]}
              onToggle={() => setPicked((p) => ({ ...p, [c.id]: !p[c.id] }))}
            />
          ))}
      </Box>
    </SectionCard>
  );
}
ProductionReplayImport.propTypes = {
  mode: PropTypes.oneOf(["observe", "files"]),
  fileKind: PropTypes.oneOf(["transcript", "dataset"]),
  footer: PropTypes.any,
  env: PropTypes.object,
  envState: PropTypes.object,
  onAdd: PropTypes.func,
  selected: PropTypes.array,
};

/* One grid per kind of row, shared by the column header and its rows. A chat
   trace is one turn, so it names its session and shows latency, not length. */
const COLS = {
  turn: "28px minmax(0, 1fr) 52px 76px 32px 52px minmax(0, 150px) 48px 60px 28px",
  other: "28px minmax(0, 1fr) 64px 56px 64px minmax(0, 190px) 48px 72px 28px",
};
const gridOf = (kind) => ({
  display: "grid",
  gridTemplateColumns: kind === "turn" ? COLS.turn : COLS.other,
  columnGap: 1.5,
  alignItems: "center",
  px: 1.5,
});
const CELL = { typography: "s3", color: "text.secondary", minWidth: 0 };
const NUM = { ...CELL, textAlign: "right", fontVariantNumeric: "tabular-nums" };
const HEADS = {
  turn: [
    "Input",
    "Trace",
    "Session",
    "Agent",
    "Result",
    "Missing",
    "Latency",
    "When",
  ],
  session: [
    "Conversation",
    "Session",
    "Agent",
    "Result",
    "Missing",
    "Length",
    "When",
  ],
  call: ["Call", "Trace", "Agent", "Result", "Missing", "Length", "When"],
  file: ["Conversation", "ID", "Agent", "Result", "Missing", "Length", "When"],
};

function RowHeader({ kind = "turn" }) {
  const head = { ...CELL, color: "text.tertiary", fontWeight: 500 };
  const cols = HEADS[kind] || HEADS.file;
  return (
    <Box
      sx={{
        ...gridOf(kind),
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <span />
      {cols.map((c, i) => (
        <Typography
          key={c}
          sx={i >= cols.length - 2 ? { ...head, textAlign: "right" } : head}
        >
          {c}
        </Typography>
      ))}
      <span />
    </Box>
  );
}

/* Who said a line, as the expanded rows label it. */
const ROLE = { caller: "Caller", agent: "Agent" };

function ConversationRow({
  kind = "turn",
  conv,
  draft,
  added,
  picked,
  onToggle,
}) {
  const [open, setOpen] = useState(false);
  const failed = conv.outcome === "failed";
  const result = added
    ? added === "drafted"
      ? "Drafted"
      : "Added"
    : conv.sourceKind
      ? failed
        ? "Failed"
        : "—"
      : failed
        ? "Failed"
        : "Passed";
  /* The evidence it holds, said by what's missing — a transcript is always there. */
  const missing = [
    !conv.evidence.startingState && "Starting state",
    !conv.evidence.tools && "tool calls",
  ].filter(Boolean);
  const missingText = missing.length
    ? missing.join(", ").replace(/^./, (c) => c.toUpperCase())
    : "—";
  /* What's shown is already scrubbed; older evidence falls back to the draft. */
  const shown =
    conv.shown ||
    (draft.productionReplay?.turns || []).map((t) => ({
      role: "caller",
      text: t.marked || t.text,
    }));
  const input =
    kind === "turn"
      ? [...shown].reverse().find((t) => t.role === "caller")?.text || ""
      : null;
  return (
    <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
      <Box
        {...clickable(() => setOpen((o) => !o), { expanded: open })}
        sx={{
          ...gridOf(kind),
          ...focusRing,
          py: 0.75,
          cursor: "pointer",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Box onClick={(e) => e.stopPropagation()}>
          <Checkbox
            size="small"
            checked={picked || !!added}
            disabled={!!added}
            onChange={onToggle}
            inputProps={{ "aria-label": `Pick ${conv.traceId}` }}
            sx={CHECKBOX_SX}
          />
        </Box>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            fontWeight: 500,
            color: added ? "text.disabled" : "text.primary",
          }}
        >
          {kind === "turn" ? (
            <MarkedFakes text={input} />
          ) : (
            <>
              {conv.topic}
              {conv.traceIds && (
                <Box
                  component="span"
                  sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
                >
                  {`${conv.traceIds.length} trace${conv.traceIds.length === 1 ? "" : "s"}`}
                </Box>
              )}
            </>
          )}
        </Typography>
        <Typography noWrap sx={{ ...CELL, fontFamily: MONO }}>
          {conv.traceId || "—"}
        </Typography>
        {kind === "turn" && (
          <Typography noWrap sx={CELL}>
            <Box component="span" sx={{ fontFamily: MONO }}>
              {conv.sessionId || "—"}
            </Box>
            {conv.turn ? ` · ${conv.turn}/${conv.turnsInSession}` : ""}
          </Typography>
        )}
        <Typography noWrap sx={CELL}>
          {conv.agentVersion || "—"}
        </Typography>
        <Typography
          noWrap
          sx={{
            ...CELL,
            color: failed && !added ? "status.danger.fg" : CELL.color,
          }}
        >
          {result}
        </Typography>
        <Typography
          noWrap
          title={
            missing.length
              ? `Not recorded in this ${kind === "turn" ? "trace" : kind}: ${missing.join(", ").toLowerCase()}`
              : ""
          }
          sx={{
            ...CELL,
            color: missing.length ? "status.warning.fg" : "text.disabled",
          }}
        >
          {missingText}
        </Typography>
        <Typography noWrap sx={NUM}>
          {conv.latencyS != null
            ? `${conv.latencyS.toFixed(1)} s`
            : conv.durationS
              ? fmtDuration(conv.durationS)
              : "—"}
        </Typography>
        <Typography noWrap sx={NUM}>
          {relativeTime(conv.at)}
        </Typography>
        <Tooltip
          title={open ? "Hide what was said" : "Show what was said"}
          arrow
        >
          <IconButton size="small" tabIndex={-1}>
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={14}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Tooltip>
      </Box>
      <Collapse in={open} unmountOnExit>
        <ConversationDetail kind={kind} conv={conv} draft={draft} />
      </Collapse>
    </Box>
  );
}

/* What was said, and what the draft is — under an expanded row. */
export function ConversationDetail({ kind = "turn", conv, draft }) {
  const failed = conv.outcome === "failed";
  /* A chat trace is one turn: its own Input and Output show; the session's
     earlier turns ride in its input (and the draft replays them), so they're
     one line that opens on click. */
  const [showEarlier, setShowEarlier] = useState(false);
  const prior = kind === "turn" ? conv.priorTurns || 0 : 0;
  const earlierTurns = kind === "turn" ? (conv.turn || 1) - 1 : 0;
  const shown =
    conv.shown ||
    (draft.productionReplay?.turns || []).map((t) => ({
      role: "caller",
      text: t.marked || t.text,
    }));
  return (
    <Stack spacing={0.5} sx={{ px: 6, py: 1.5, bgcolor: "background.neutral" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ pb: 0.5, flexWrap: "wrap" }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {[
            kind === "turn" && conv.sessionId && !prior
              ? `Session ${conv.sessionId} · turn ${conv.turn} of ${conv.turnsInSession}`
              : null,
            conv.traceIds
              ? `Traces ${conv.traceIds[0]} to ${conv.traceIds[conv.traceIds.length - 1]}`
              : null,
            kind !== "turn" ? conv.channel : null,
            conv.spans ? `${conv.spans} spans` : null,
            kind === "turn"
              ? conv.toolCalls
                ? `${conv.toolCalls} tool call${conv.toolCalls === 1 ? "" : "s"}${conv.evidence.tools ? "" : ", not recorded"}`
                : "no tool calls"
              : null,
            conv.sourceKind && !failed && conv.expected
              ? `expected: ${conv.expected}`
              : null,
            [
              "transcript",
              kind !== "turn" && conv.evidence.tools ? "tool calls" : null,
              conv.evidence.startingState ? "starting state" : null,
            ]
              .filter(Boolean)
              .join(", "),
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
        <PersonalDataTag row={draft} />
      </Stack>
      {shown.map((t, i) => {
        const thisTrace = kind === "turn" && i >= prior;
        const earlier = kind === "turn" && !thisTrace;
        if (earlier) return null;
        return (
          <Stack key={i} direction="row" spacing={1.25} alignItems="baseline">
            <Typography
              sx={{
                typography: "s3",
                color: "text.disabled",
                width: 76,
                flexShrink: 0,
              }}
            >
              {kind === "turn" && thisTrace
                ? t.role === "caller"
                  ? "Input"
                  : "Output"
                : kind === "session" && conv.shownTraceAt?.[i]
                  ? `${ROLE[t.role]} · ${conv.shownTraceAt[i]}`
                  : ROLE[t.role] || "Caller"}
            </Typography>
            <Typography
              sx={{
                typography: "s2",
                color: earlier ? "text.disabled" : "text.secondary",
              }}
            >
              <MarkedFakes text={t.text} />
            </Typography>
          </Stack>
        );
      })}
      {prior > 0 && (
        <Stack spacing={0.5} sx={{ pt: 0.5 }}>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {earlierTurns === 1
              ? `Turn 1 of session ${conv.sessionId} comes with it · `
              : `Turns 1–${earlierTurns} of session ${conv.sessionId} come with it · `}
            <TextLink onClick={() => setShowEarlier((v) => !v)}>
              {showEarlier ? "Hide" : "Show"}
            </TextLink>
          </Typography>
          {showEarlier &&
            shown.slice(0, prior).map((t, i) => (
              <Stack
                key={`e${i}`}
                direction="row"
                spacing={1.25}
                alignItems="baseline"
              >
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.disabled",
                    width: 76,
                    flexShrink: 0,
                  }}
                >
                  {ROLE[t.role] || "Caller"}
                </Typography>
                <Typography sx={{ typography: "s2", color: "text.disabled" }}>
                  <MarkedFakes text={t.text} />
                </Typography>
              </Stack>
            ))}
        </Stack>
      )}
      <Typography sx={{ typography: "s3", color: "text.tertiary", pt: 0.5 }}>
        {`Persona inferred: ${draft.persona?.name} · ${draft.persona?.archetype}. The agent's side isn't replayed.`}
      </Typography>
    </Stack>
  );
}
ConversationDetail.propTypes = {
  kind: PropTypes.string,
  conv: PropTypes.object.isRequired,
  draft: PropTypes.object.isRequired,
};

/* A replayed turn with each fake value (put in place of personal data)
   underlined, so it doesn't read as the real caller's details. */
function MarkedFakes({ text }) {
  const parts = String(text).split(
    new RegExp(`${FAKE_OPEN}(.*?)${FAKE_CLOSE}`, "g"),
  );
  return parts.map((part, i) =>
    i % 2 ? (
      <Box
        key={i}
        component="span"
        title="Replaced with a fake value"
        sx={{
          color: "text.primary",
          textDecoration: "underline dotted",
          textUnderlineOffset: "3px",
          cursor: "help",
        }}
      >
        {part}
      </Box>
    ) : (
      part
    ),
  );
}
MarkedFakes.propTypes = { text: PropTypes.string };

RowHeader.propTypes = { kind: PropTypes.string };

ConversationRow.propTypes = {
  kind: PropTypes.string,
  conv: PropTypes.object,
  draft: PropTypes.object,
  /* "added" | "drafted" | null */
  added: PropTypes.string,
  picked: PropTypes.bool,
  onToggle: PropTypes.func,
};
