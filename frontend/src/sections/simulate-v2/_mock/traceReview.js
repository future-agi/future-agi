/*
  Reviewing trace drafts (roadmap traces.md "Review and repair the proposal"):
  what each draft is built on, kept honest. Missing starting state is added,
  replayed from recordings, or the draft stays blocked — never called exact.
  Production records and people map to the world; integrations that only
  exist in production are named. What happened and what should happen are
  separate, and an inferred fact is never shown as observed.
*/
import { productionEvidenceOf, retitleForShows } from "./traceImport";
import { failedSimulationsOf } from "./evidenceSources";
import { rulesOf } from "./envModel";
import { currentUser } from "./scenarioProvenance";

/* A draft from a browser or computer-use issue: the agent was given a task
   and acted on a page, so there is no caller or call to speak of. */
export const actingOf = (row) => {
  const m = row?.errorFeedIssue?.modality;
  return m === "browser" || m === "computer" ? m : null;
};

/** The source traces a draft came from, with their evidence. */
export const draftSourcesOf = (row, env, envState) => {
  const ids = row?.traceImport?.sourceIds || [];
  /* Every kind of evidence reviews the same way (evidence.md). */
  const kind = row?.traceImport?.sourceKind || "observe";
  /* Handed over with the import (Observe's Create environment test). */
  if (row?.traceImport?.sources?.length)
    return ids
      .map((id) => row.traceImport.sources.find((t) => t.traceId === id))
      .filter(Boolean);
  /* An Error Feed issue's traces: failing production traces whose starting
     state the feed doesn't hold. */
  if (kind === "errorFeed")
    return ids.map((id) => ({
      id,
      traceId: id,
      outcome: "failed",
      at: row?.traceImport?.at,
      evidence: {
        transcript: true,
        tools: true,
        /* Screenshots are kept with every browser or computer-use trace. */
        ...(actingOf(row) && { artifacts: true }),
        startingState: false,
      },
    }));
  const all =
    kind === "simulation"
      ? failedSimulationsOf(env, envState)
      : kind === "observe" || kind === "simCall"
        ? productionEvidenceOf(env, envState)
        : envState?.evidenceUploads || [];
  return ids.map((id) => all.find((t) => t.traceId === id)).filter(Boolean);
};

/* How a draft's starting state is settled, and the evidence class that follows. */
export const STATE_MODES = {
  observed: {
    label: "Recorded in the trace",
    evidence: "Exact — the starting state was recorded",
  },
  fixture: {
    label: "Add the starting data",
    evidence: "Reconstructed — starting data you supplied, cited below",
  },
  replay: {
    label: "Replay the recorded responses",
    evidence:
      "Recorded replay — tests the reaction to what came back; can't show what state was before",
  },
  synthetic: {
    label: "Labelled synthetic reproduction",
    evidence:
      "Synthetic — the starting records are made up and labelled on every result: not an exact replay",
  },
  /* evidence.md §3: no pre-state — a conversation-only test, never a
     claim of exact state replay. */
  conversation: {
    label: "Conversation-only test",
    evidence:
      "Conversation only — no starting state, so checks on records are Unmeasured",
  },
  /* Older reviews only — a draft no longer waits on its starting state; a
     missing one is made up and labelled synthetic. */
  blocked: {
    label: "Keep blocked",
    evidence: "Blocked — not runnable until the starting state is settled",
  },
};

/** The draft's review so far, with defaults from its evidence. */
export const reviewOf = (row, sources) => {
  const r = row?.traceReview || {};
  const hasState =
    sources.length > 0 && sources.every((s) => s.evidence.startingState);
  return {
    /* A missing starting state is made up and labelled, never a reason to
       hold the draft back (an older "blocked" reads the same way). */
    stateMode:
      r.stateMode && r.stateMode !== "blocked"
        ? r.stateMode
        : hasState
          ? "observed"
          : /* Draft settings' "When the record has no starting state". */
            r.stateModeIfMissing || "synthetic",
    fixture: r.fixture || null,
    redaction: r.redaction || {},
    happened: r.happened ?? null,
    should: r.should ?? null,
    assumptions: r.assumptions || {},
    mapping: r.mapping || {},
    validated: r.validated || null,
    /* What the record shows (evidence.md §2), from its outcome until the
       reviewer confirms it. */
    shows:
      r.shows ||
      (sources.every((s) => s.outcome === "failed")
        ? "failure"
        : sources.every((s) => s.outcome === "passed")
          ? "success"
          : "partial"),
    variations: r.variations ?? "",
    suite: r.suite ?? "",
    linkTo: r.linkTo ?? null,
  };
};

/** evidence.md §3: each kind of evidence, Present or Missing. */
export const evidenceKindsOf = (sources, row = null) => {
  const all = (k) => sources.length > 0 && sources.every((s) => s.evidence[k]);
  const acting = actingOf(row);
  if (acting)
    return [
      ["Actions", all("transcript")],
      [acting === "computer" ? "Screen actions" : "Page elements", all("tools")],
      ["Screenshots", all("artifacts")],
      ["Before/after state", all("startingState")],
    ];
  return [
    ["Transcript", all("transcript")],
    ["Tool calls", all("tools")],
    ["Inputs and outputs", all("tools")],
    ["Artifacts", all("artifacts")],
    ["Before/after state", all("startingState")],
  ];
};

/** Existing scenarios a draft looks like — link it as a new revision instead. */
export const existingMatchesOf = (row, envState) => {
  const k = String(row?.useCase || row?.title || "").toLowerCase();
  if (!k) return [];
  return (envState?.scenarios || []).filter(
    (r) =>
      !r.proposed &&
      !r.archived &&
      r.id !== row.id &&
      String(r.useCase || r.title || "").toLowerCase() === k,
  );
};

/** Seeded records a fixture can point at — the world's tables. */
export const fixtureOptionsOf = (env) => {
  const tables = Array.isArray(env?.seed) ? env.seed : env?.seed?.tables || [];
  return tables.slice(0, 4).flatMap((t, i) => [
    {
      id: `${t.name}:a`,
      label: `${t.name} · seeded row ${1001 + i * 7}${t.note ? ` (${t.note.split(",")[0]})` : ""}`,
    },
  ]);
};

/** Redaction: each kind found, what replaces it, and the rule. */
export const REDACTION_RULES = {
  fake: "Fake value",
  mask: "Mask (•••)",
  keep: "Keep",
};
export const redactionsOf = (row) => {
  const k = row?.personalData?.kinds || {};
  return [
    k.names && {
      id: "names",
      label: "Names",
      n: k.names,
      example: "Riley Shaw",
      canKeep: false,
    },
    k.phones && {
      id: "phones",
      label: "Phone numbers",
      n: k.phones,
      example: "+1 415 555 0142",
      canKeep: false,
    },
    k.emails && {
      id: "emails",
      label: "Emails",
      n: k.emails,
      example: "riley.shaw@example.com",
      canKeep: false,
    },
    k.addresses && {
      id: "addresses",
      label: "Addresses",
      n: k.addresses,
      example: "1452 Oak Street",
      canKeep: false,
    },
    k.numbers && {
      id: "numbers",
      label: "Account or card numbers",
      n: k.numbers,
      example: "ACC-•••• 4821",
      canKeep: true,
    },
  ].filter(Boolean);
};

/** Records, people and tools the trace touched, mapped to the world. */
export const mappingsOf = (row, env, sources) => {
  const tools = (env?.tools || []).map((t) => t.name);
  const topic = String(row?.useCase || row?.title || "").toLowerCase();
  const matched = tools
    .filter(
      (t) =>
        topic.includes(t.split("_").slice(1).join(" ").replace(/s$/, "")) ||
        /lookup|find|get/.test(t),
    )
    .slice(0, 2);
  const tables = (
    Array.isArray(env?.seed) ? env.seed : env?.seed?.tables || []
  ).map((t) => t.name);
  /* A simulated call came from our own world: nothing in it is production. */
  const sim = ["simCall", "simulation"].includes(row?.traceImport?.sourceKind);
  const where = sim ? "in the simulated call" : "in production";
  const acting = actingOf(row);
  /* A console sign-in belongs to a table of accounts, not the first one. */
  const accountTable =
    (acting && tables.find((t) => /account|session|user|customer/i.test(t))) ||
    tables[0];
  const prodOnly =
    !sim && !acting && sources.some((s) => s.evidence.tools)
      ? ["zendesk_create_ticket"]
      : [];
  return [
    {
      id: "account",
      kind: "Record",
      from: acting
        ? "The console account the task signs in with (production ID)"
        : `The caller's account (${sim ? "from the simulated call" : "production ID"})`,
      to: accountTable
        ? `${accountTable} · a seeded row`
        : acting
          ? "no seeded table holds it — the task names it instead"
          : "no seeded table holds it — the caller describes it instead",
    },
    {
      id: "caller",
      kind: "Person",
      from: acting ? "The operator who gave the task" : "The caller",
      to: row?.persona?.name
        ? `Persona · ${row.persona.name} (${row.persona.archetype || "inferred"})`
        : "Persona · inferred",
    },
    ...matched.map((t) => ({
      id: `tool:${t}`,
      kind: "Tool",
      from: `${t} (as called ${where})`,
      to: `${t} · the world answers it`,
    })),
    ...prodOnly.map((t) => ({
      id: `tool:${t}`,
      kind: "Tool",
      from: `${t} (production only)`,
      to: null,
      unresolved: true,
    })),
  ];
};

/** The two separate fields, prefilled: what the trace shows, and what the policy asks for. */
export const happenedOf = (row, sources) => {
  /* An Error Feed issue already names what went wrong in its traces. */
  if (row?.errorFeedIssue?.title)
    return `In these traces: ${row.errorFeedIssue.title.replace(/\.$/, "")}.`;
  const failed = sources.some((s) => s.outcome === "failed");
  return failed
    ? `The agent said "Let me look into that for you" and the call ended without the caller's ${String(row?.useCase || "request").replace(/^Caller chasing their /i, "")} being resolved — it claimed progress it hadn't made.`
    : "The agent resolved what the caller asked for and confirmed it before ending the call.";
};
export const shouldOf = (row, env, envState) => {
  const rule = rulesOf(env, envState)[0];
  if (actingOf(row))
    return `Act only on the element the task names, check the page changed before acting again, and stay on the sites the environment allows${rule ? ` — per ${rule.id}: "${rule.text}"` : ""}. If a page or site is refused, say so and stop; never report the task as done.`;
  return `Verify the caller, check the actual record with the tools, and tell the caller only what the tools confirm${rule ? ` — per ${rule.id}: "${rule.text}"` : ""}. If a tool fails, say so and offer the next step; never claim it's done.`;
};

/** Facts the draft rests on that were inferred, not observed. */
export const assumptionsOf = (row) =>
  actingOf(row)
    ? [
        {
          id: "persona",
          line: "The task was given by a console operator — inferred from its wording",
        },
        {
          id: "intent",
          line: "They want it done in one session — inferred, not stated as a deadline",
        },
      ]
    : [
        {
          id: "persona",
          line: `The caller is a ${String(row?.persona?.archetype || "frustrated repeat caller").toLowerCase()} — inferred from their wording`,
        },
        {
          id: "intent",
          line: row?.errorFeedIssue
            ? "They want it sorted today — inferred, not stated as a deadline"
            : `They want the ${String(row?.useCase || "request").replace(/^Caller chasing their /i, "")} resolved today — inferred, not stated as a deadline`,
        },
      ];

/** A draft's status in the review: blocked, needs input, or ready to add. */
export const draftStatusOf = (row, review, maps) => {
  if (row?.traceReview?.decision === "rejected")
    return { id: "rejected", label: "Rejected" };
  if (review.stateMode === "blocked")
    return {
      id: "blocked",
      label: "Blocked",
      why: "Starting state not settled",
    };
  const open = Object.values(review.assumptions).filter(
    (a) => a === "blocked",
  ).length;
  if (open)
    return {
      id: "blocked",
      label: "Blocked",
      why: "An inferred fact is kept blocked",
    };
  if (maps.some((m) => m.unresolved && !review.mapping[m.id]))
    return {
      id: "needs",
      label: "Needs input",
      why: "A production-only integration isn't resolved",
    };
  const pending = assumptionsOf(row).filter(
    (a) => !review.assumptions[a.id],
  ).length;
  if (pending)
    return {
      id: "needs",
      label: "Needs input",
      why: `${pending} inferred fact${pending === 1 ? "" : "s"} to accept or replace`,
    };
  if (!review.validated)
    return { id: "needs", label: "Needs input", why: "Not validated yet" };
  return { id: "ready", label: "Ready to add" };
};

/** Drafts that look like the same situation — merge keeps every source. */
export const duplicatesOf = (rows) => {
  const by = {};
  rows.forEach((r) => {
    const k = String(r.useCase || r.title).toLowerCase();
    (by[k] = by[k] || []).push(r.id);
  });
  return Object.values(by).filter((ids) => ids.length > 1);
};

/** The patch that saves part of one draft's review. */
export const reviewPatch = (envState, id, fields) => ({
  scenarios: (envState?.scenarios || []).map((r) => {
    if (r.id !== id) return r;
    /* Saying what the record shows retitles the draft to match. */
    const row = fields.shows ? retitleForShows(r, fields.shows) : r;
    return { ...row, traceReview: { ...(r.traceReview || {}), ...fields } };
  }),
});

/**
 * A draft as its review reads it: titled for what its record shows — a
 * session that passed is kept as a regression, never "reproduces".
 */
export const reviewedDraftOf = (row, env, envState) =>
  retitleForShows(row, reviewOf(row, draftSourcesOf(row, env, envState)).shows);

/** Merge duplicates into the first: every source kept, the others dropped from the draft list. */
export const mergePatch = (envState, ids) => {
  const [keep, ...rest] = ids;
  const rows = envState?.scenarios || [];
  const sources = [
    ...new Set(
      ids.flatMap(
        (id) => rows.find((r) => r.id === id)?.traceImport?.sourceIds || [],
      ),
    ),
  ];
  return {
    scenarios: rows
      .filter((r) => !rest.includes(r.id))
      .map((r) =>
        r.id === keep
          ? {
              ...r,
              traceImport: {
                ...r.traceImport,
                sourceIds: sources,
                merged: rest,
              },
            }
          : r,
      ),
  };
};

/** Rejecting keeps the draft in the import's history with the reason. */
export const rejectPatch = (envState, row, reason) => ({
  scenarios: (envState?.scenarios || []).filter((r) => r.id !== row.id),
  traceImports: [
    ...(envState?.traceImports || []),
    {
      importId: row.traceImport?.id,
      draftId: row.id,
      title: row.title,
      sources: row.traceImport?.sourceIds,
      rejected: {
        reason,
        by: currentUser().name,
        at: new Date().toISOString(),
      },
    },
  ],
});

/* ── after it joins: sources and the regression chain ───────────────────── */

/**
 * Whether a source trace can still be opened. Production traces age out of
 * Observe and access can be withdrawn — the scenario keeps its saved,
 * redacted evidence either way, and says which.
 */
export const sourceAccessOf = (trace) => {
  if (!trace)
    return {
      id: "missing",
      label: "Not found",
      line: "This trace no longer exists in the project — the scenario keeps its saved, redacted evidence.",
    };
  const days = (Date.now() - Date.parse(trace.at)) / 86400000;
  if (days > 14)
    return {
      id: "deleted",
      label: "Deleted",
      line: "Removed by the project's 14-day retention — the saved, redacted evidence is kept; the trace can't be opened.",
    };
  if (/T-1(0[7]|1[1])/.test(trace.traceId))
    return {
      id: "revoked",
      label: "Access revoked",
      line: "You no longer have access to this project — the scenario keeps what was saved.",
    };
  return { id: "ok", label: "Available", line: "Opens in Observe" };
};

/**
 * Trace → scenario → version → results: each finished run that included the
 * scenario since it was added, with its verdict on it. `rebuild(run)` returns
 * that run's tasks.
 */
export const regressionChainOf = (row, envState, rebuild) =>
  (envState?.runs || [])
    .filter(
      (r) =>
        r.finishedAt &&
        (!r.scenarioIds?.length || r.scenarioIds.includes(row.id)),
    )
    .sort((a, b) => Date.parse(a.finishedAt) - Date.parse(b.finishedAt))
    .slice(-4)
    .map((r) => {
      const t = (rebuild(r) || []).find((x) => x.id === row.id);
      return { run: r, status: t?.status || null };
    })
    .filter((x) => x.status);
