// Approved backend capabilities, grouped by the registry's integration key.
// A surface is visible only when its registered group enables it. The registry
// tests reject unknown IDs and claims from another group. Keep unsupported
// paths absent until an endpoint and its tenant-isolation checks are available.

/** @type {Readonly<Record<"L1"|"L2"|"L3"|"L4"|"L5"|"L6"|"XP"|"RES"|"IN"|"ORG"|"GRID"|"EVAL"|"COLLAB"|"SRC", readonly string[]>>} */
export const MADE_REAL = Object.freeze({
  L1: Object.freeze([
    // Backend dataset list supports name search, sorting and pagination.
    "list.real",
    // Cell edits, row deletion and row duplication use the classic grid API.
    "dataset.gridWrites",
  ]),
  L2: Object.freeze([]),
  // The classic Experiments tab uses experiments/v2/list/ and still requires
  // experimentsBasic to be enabled.
  L3: Object.freeze(["dataset.tab.experiments"]),
  // Column writes persist role metadata; get-dataset-table returns it.
  // Experiment wizard actions remain gated by experimentsBasic.
  L4: Object.freeze(["dataset.columnRole"]),
  L5: Object.freeze([]),
  // Registry-native surfaces are controlled by their own shown flags.
  L6: Object.freeze([]),
  // BEGIN XP claims (append only; include the two-tenant walk id)
  XP: Object.freeze([
    // T-XP claims go here after acceptance.
    "exp.rerun", // PROMPT-E2E-002: classic prompt/model variants.
    "exp.runControl", // DATA-E2E-021
    "exp.new.scope", // EXP-E2E-005
    "exp.new.splitScope", // EXP-E2E-006
    // 708 add.61a F02: the New experiment kinds
    // menu, Agent graph only. Already running (exp.new.runningSources, SRC)
    // stays unclaimed. Dark while experimentsBasic is OFF (experiments child
    // of exp.new). Agent targets are admitted by the server's GraphVersion
    // authorization check (experiment_target_admission.py).
    "exp.new.kindMenu", // PROMPT-E2E-007
    // An experiment's name and description: the V2 create saves a typed
    // description, and an Edit's changed name or description is saved by its
    // own PUT (ExperimentUpdateV2), as the list's Rename does.
    "exp.rename", // EXP-E2E-009
    // Record a run or start an experiment from a previous run.
    "exp.new.record", // DSX-WALK-XP-12
    // Experiment run settings: trials, concurrency, and spend cap.
    "exp.new.runSettings", // EXP-E2E-005
  ]),
  // END XP claims

  // BEGIN RES claims (append only; include the two-tenant walk id)
  RES: Object.freeze([
    // Each accepted Results walk claims only its own door.
    "exp.results.addToDataset", // DSX-WALK-RES-21
    "exp.results.summary", // DSX-WALK-RES-51
    // A dataset row's runs across experiments: the Row view's Runs tab.
    "dataset.rowExtras.runs", // DATA-E2E-179
    // Find and open dataset runs from the command palette.
    "palette.runs", // DSX-WALK-RES-67
    // Preview evaluation version changes and adopt a version for a run.
    "exp.results.evalVersionImpact", // DSX-WALK-RES-64
    "exp.results.traces", // DSX-WALK-RES-63
    // Dataset Summary enhancements and voice summary metrics.
    "dataset.tab.summary", // DSX-WALK-RES-61
    // Compare runs and side-by-side task comparison.
    "exp.compare", // EXP-E2E-014
    // Results matrix, dataset baseline pin, and result columns.
    "exp.results.matrix", // PREWALK-E2E-001
    // Agent graph result paths.
    "exp.results.paths", // PREWALK-E2E-001
    // Best of N analysis over stored scores.
    "exp.results.bestOf", // DSX-WALK-RES-51
    // Iterate dock runs and durable run-local drafts.
    "exp.results.iterateDock", // DSX-WALK-RES-52
    // Cross-dataset workspace leaderboards.
    "exp.leaderboards", // DSX-WALK-RES-66
  ]),
  // END RES claims

  // BEGIN IN claims (append only; include the two-tenant walk id)
  IN: Object.freeze([
    // T-IN claims go here after acceptance.
    "dataset.addBlankRow", // DSX-WALK-IN-01
    "dataset.imports.blankGrid", // DSX-WALK-IN-02
    "dataset.upload", // DSX-WALK-IN-04
    // Import a specific Hugging Face dataset revision.
    "hf.revision", // DATA-E2E-014
    // Generate rows tile in Add rows.
    "dataset.imports.generateRowsTile", // DATA-E2E-016
    // Saved import sources, refresh, and import batches.
    "dataset.imports.sources", // DSX-WALK-IN-05
    // File import column roles and JSON/flatten transforms.
    "dataset.imports.columnRoles", // DSX-WALK-IN-12
    "dataset.imports.transforms", // DSX-WALK-IN-13
    // Hugging Face curated benchmark ordering.
    "hf.curated", // DSX-WALK-IN-15
    // Generate more like selected rows and KB-grounded row generation.
    "synthetic.extras", // DATA-E2E-037
  ]),
  // END IN claims

  // BEGIN ORG claims (append only; include the two-tenant walk id)
  ORG: Object.freeze([
    // T-ORG claims go here after acceptance.
    // DATA-E2E-004: dataset name, description and tags from the list row and header.
    "dataset.settings",
    // DATA-E2E-020: persisted workspace folders, Organize and drag moves.
    "list.organize.folders",
    // DATA-E2E-006: typed metadata merge/delete and scoped readback.
    // Visibility is not proof: the live dataset_metadata capability gates saves.
    "list.organize.metadata",
    "dataset.duplicateMove", // DSX-WALK-ORG-51
    "dataset.list.columns", // DSX-WALK-ORG-52
    "dataset.switcher", // DSX-WALK-ORG-53
    "list.organize.star", // DSX-WALK-ORG-55
    // Dataset list query, facets, and group by.
    "list.organize.query", // DATA-E2E-024
    // Scoped API keys (full and read-only Observe access).
    "keys.ingestScopes", // SET-E2E-009
  ]),
  // END ORG claims

  // BEGIN GRID claims (append only; include the two-tenant walk id)
  GRID: Object.freeze([
    // T-GRID claims go here after acceptance.
    "dataset.splits", // DATA-E2E-008
    "dataset.export", // DATA-E2E-005
    "dataset.filtersSystem.pills", // DATA-E2E-048
    "dataset.runPromptEdit", // DATA-E2E-009, DATA-E2E-011
    "dataset.savedViews", // DATA-E2E-049
    // Copy a row's API path and API call.
    "dataset.rowApiPath", // DSX-WALK-GRID-15
    "dataset.versions", // DSX-WALK-GRID-11
    // Expression filters and persisted expression columns.
    "dataset.filtersSystem.expressions", // DSX-WALK-GRID-13
  ]),
  // END GRID claims

  // BEGIN EVAL claims (append only; include the two-tenant walk id)
  EVAL: Object.freeze([
    // T-EVAL claims go here after acceptance.
    "evals.dag", // EVAL-E2E-072
    // evals.remote stays unclaimed (main ruling t37): REMOTE-E2E-001 has no
    // flow spec or passing walk yet, so its five paths stay refused too.
    // The pass threshold set in a dataset evaluation's editor, saved on that
    // evaluation's run settings without saving a new version.
    "evals.editorPassThreshold", // EVAL-E2E-017
    // The evaluation editor's header naming the saved version configured.
    "evals.editorHeader", // EVAL-E2E-018
    "dataset.evalVersionNotice", // DSX-WALK-EVAL-02
    "dataset.evalVersions", // DSX-WALK-EVAL-03
    "dataset.experimentDefaults", // DSX-WALK-EVAL-04
    "evals.createOutputType", // DSX-WALK-EVAL-06
    "evals.groups", // DSX-WALK-EVAL-07
    "exp.new.evalCardChips", // DSX-WALK-EVAL-08
    "evals.agreement", // DSX-WALK-EVAL-81
    "exp.new.readsTable", // DSX-WALK-EVAL-84
    "exp.new.savedInputReads", // DSX-WALK-EVAL-85
    "palette.glossary", // DSX-WALK-EVAL-87
    "shell.notFound.page", // DSX-WALK-EVAL-88
    // Configure composite jury seats and inspect the jury report.
    "evals.jury", // DSX-WALK-EVAL-93
    // Inspect and configure dataset evaluation scoring semantics.
    "dataset.evalScoring", // DSX-WALK-EVAL-92
    // Improve a judge's instructions from human labels with the workspace's own key.
    "evals.agreementTools", // DSX-WALK-EVAL-95
  ]),
  // END EVAL claims

  // BEGIN COLLAB claims (append only; include the two-tenant walk id)
  COLLAB: Object.freeze([
    // T-COLLAB claims go here after acceptance.
    // The workspace tag registry and an experiment's tags: the server serves
    // the list (with each experiment's tags), create, edit, delete and the
    // experiment's PUT, each scoped to the caller's workspace.
    "dataset.collab.tags", // EXP-E2E-010
    // Browse the dataset and workspace audit log.
    "dataset.audit", // DSX-WALK-COLLAB-16
    // Inspect row activity history and filter its events.
    "dataset.rowExtras.activity", // DSX-WALK-COLLAB-11
    // Translate dataset rows from the row and grid controls.
    "dataset.collab.translate", // DSX-WALK-COLLAB-14
    // Row comments, assignments, corrections, reviews, QA invites, and sharing.
    "dataset.collab.comments", // DSX-WALK-COLLAB-02
    "dataset.collab.assignments", // DSX-WALK-COLLAB-02
    "dataset.collab.corrections", // DSX-WALK-COLLAB-04
    "dataset.collab.reviews", // DSX-WALK-COLLAB-03
    "dataset.collab.sendToQa", // DSX-WALK-COLLAB-03
    "dataset.share", // DSX-WALK-COLLAB-03
  ]),
  // END COLLAB claims

  // BEGIN SRC claims (append only; include the two-tenant walk id)
  SRC: Object.freeze([
    // T-SRC claims go here after acceptance.
    // Shown so "Already running" sources can be reviewed.
    "exp.new.runningSources", // EXP-E2E-008
    "dataset.sdkRunTraces", // DSX-WALK-SRC-01
    // Connected machines and cooperative local-run activity/control.
    "runners.connect", // DSX-WALK-SRC-01
  ]),
  // END SRC claims
});

/** @type {Readonly<Record<string, readonly string[]>>} */
export const MADE_REAL_PATHS = Object.freeze({
  L1: Object.freeze([]),
  L2: Object.freeze([]),
  L3: Object.freeze([]),
  L4: Object.freeze([]),
  L5: Object.freeze([]),
  L6: Object.freeze([]),
  // BEGIN XP paths (append only; include the two-tenant walk id)
  XP: Object.freeze([
    // T-XP paths go here after acceptance.
    "/model-hub/experiments/v2/{experiment_id}/resume/", // DATA-E2E-021
    // Persist a recorded experiment run.
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/", // DSX-WALK-XP-12
  ]),
  // END XP paths

  // BEGIN RES paths (append only; include the two-tenant walk id)
  RES: Object.freeze([
    // The copy dialog and its grid read; the new target has its own route.
    "/model-hub/datasets/{dataset_id}/rows/from-results/", // DSX-WALK-RES-21
    "/model-hub/datasets/new/rows/from-results/", // DSX-WALK-RES-21
    "/model-hub/datasets/{dataset_id}/results/", // DSX-WALK-RES-21
    // Summary and both hosts' run/baseline/config readers.
    "/model-hub/datasets/{dataset_id}/results/analysis/", // DSX-WALK-RES-51
    "/model-hub/datasets/{dataset_id}/runs/", // DSX-WALK-RES-51
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/runs/", // DATA-E2E-179
    // Preview the impact of an evaluation version on a run.
    "/model-hub/eval-templates/{template_id}/versions/{version}/preview/", // DSX-WALK-RES-64
    // Summary derived metrics and classification setup.
    "/model-hub/datasets/{dataset_id}/derived-metrics/", // DSX-WALK-RES-51
    "/model-hub/datasets/{dataset_id}/classification/", // DSX-WALK-RES-51
    // Matrix baseline pin and retained result columns.
    "/model-hub/datasets/{dataset_id}/baseline/", // PREWALK-E2E-001
    "/model-hub/datasets/{dataset_id}/result-columns/", // PREWALK-E2E-001
    "/model-hub/datasets/{dataset_id}/result-columns/values/", // PREWALK-E2E-001
    // Agent graph run paths.
    "/model-hub/r4/runs/{run_id}/paths/", // PREWALK-E2E-001
    // Best of N over stored scores.
    "/model-hub/datasets/{dataset_id}/best-of/", // DSX-WALK-RES-51
    // Iterate dock runs and durable drafts.
    "/model-hub/experiments/v2/{experiment_id}/runs/", // DSX-WALK-RES-52
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/", // DSX-WALK-RES-52
    // Workspace leaderboards.
    "/model-hub/leaderboards/", // DSX-WALK-RES-66
    "/model-hub/leaderboards/{leaderboard_id}/", // DSX-WALK-RES-66
    // Dataset voice summary metrics.
    "/model-hub/r4/datasets/{dataset_id}/voice-summary/", // DSX-WALK-RES-61
    // Compare runs and side-by-side task review.
    "/model-hub/datasets/{dataset_id}/task-compare/", // EXP-E2E-014
    "/model-hub/datasets/{dataset_id}/task-compare/review/", // EXP-E2E-014
    "/model-hub/results/match/", // EXP-E2E-014
  ]),
  // END RES paths

  // BEGIN IN paths (append only; include the two-tenant walk id)
  IN: Object.freeze([
    // T-IN paths go here after acceptance.
    // Dataset imports and saved sources.
    "/model-hub/datasets/imports/", // DSX-WALK-IN-05
    "/model-hub/datasets/imports/jobs/{job_id}/", // DSX-WALK-IN-05
    "/model-hub/datasets/{dataset_id}/sources/", // DSX-WALK-IN-05
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/", // DSX-WALK-IN-05
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/", // DSX-WALK-IN-05
  ]),
  // END IN paths

  // BEGIN ORG paths (append only; include the two-tenant walk id)
  ORG: Object.freeze([
    // T-ORG paths go here after acceptance.
    "/model-hub/datasets/{dataset_id}/star/", // DSX-WALK-ORG-55
    // Dataset list query, facets, and group by.
    "/model-hub/datasets/query/", // DATA-E2E-024
  ]),
  // END ORG paths

  // BEGIN GRID paths (append only; include the two-tenant walk id)
  GRID: Object.freeze([
    // T-GRID paths go here after acceptance.
    "/model-hub/r3/saved-views/", // DATA-E2E-049
    "/model-hub/r3/saved-views/{view_id}/", // DATA-E2E-049
    "/model-hub/datasets/{dataset_id}/versions/", // DSX-WALK-GRID-11
    "/model-hub/datasets/{dataset_id}/versions/{version_id}/", // DSX-WALK-GRID-11
    "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/", // DSX-WALK-GRID-11
    "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/", // DSX-WALK-GRID-11
    // Persisted expression columns.
    "/model-hub/develops/{dataset_id}/add_expression_column/", // DSX-WALK-GRID-13
  ]),
  // END GRID paths

  // BEGIN EVAL paths (append only; include the two-tenant walk id)
  EVAL: Object.freeze([
    // T-EVAL paths go here after acceptance.
    "/model-hub/eval-templates/create-dag/", // EVAL-E2E-072
    "/model-hub/eval-templates/{template_id}/dag/", // EVAL-E2E-072
    "/model-hub/eval-templates/dag/execute-adhoc/", // EVAL-E2E-072
    "/model-hub/eval-templates/{template_id}/dag/paths/", // EVAL-E2E-072
    "/model-hub/eval-templates/{template_id}/agreement/", // EVAL-E2E-080
    // The five remote paths (REMOTE-E2E-001) stay refused until their walk
    // passes (main ruling t37).
    // Read the composite jury report.
    "/model-hub/eval-templates/{template_id}/composite/jury/", // DSX-WALK-EVAL-93
    // Improve a judge's instructions from human labels.
    "/model-hub/eval-templates/{template_id}/improve/", // DSX-WALK-EVAL-95
  ]),
  // END EVAL paths

  // BEGIN COLLAB paths (append only; include the two-tenant walk id)
  COLLAB: Object.freeze([
    // T-COLLAB paths go here after acceptance.
    "/model-hub/tags/", // EXP-E2E-010
    "/model-hub/tags/{tag_id}/", // EXP-E2E-010
    "/model-hub/experiments/v2/{experiment_id}/tags/", // EXP-E2E-010
    // Read workspace audit events.
    "/model-hub/audit/", // DSX-WALK-COLLAB-16
    // Read a row's activity history.
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/", // DSX-WALK-COLLAB-11
    // Read and submit dataset translations.
    "/model-hub/datasets/{dataset_id}/translate/", // DSX-WALK-COLLAB-14
    // Row comments and thread replies.
    "/model-hub/datasets/{dataset_id}/comments/", // DSX-WALK-COLLAB-02
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/", // DSX-WALK-COLLAB-02
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/", // DSX-WALK-COLLAB-02
    // Row assignments.
    "/model-hub/datasets/{dataset_id}/assignments/", // DSX-WALK-COLLAB-02
    "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/", // DSX-WALK-COLLAB-02
    // Proposed cell corrections.
    "/model-hub/datasets/{dataset_id}/corrections/", // DSX-WALK-COLLAB-04
    "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/", // DSX-WALK-COLLAB-04
    // Result reviews and public review links.
    "/model-hub/datasets/{dataset_id}/result-reviews/", // DSX-WALK-COLLAB-03
    "/model-hub/review-links/{token}/", // DSX-WALK-COLLAB-03
    "/model-hub/review-links/{token}/items/{item_id}/", // DSX-WALK-COLLAB-03
    // Annotation queue reviewer invites.
    "/model-hub/annotation-queues/{queue_id}/invites/", // DSX-WALK-COLLAB-03
    "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/", // DSX-WALK-COLLAB-03
    // Dataset access grants and workspace sharing policy.
    "/model-hub/datasets/{dataset_id}/access/", // DSX-WALK-COLLAB-03
    "/model-hub/workspaces/{workspace_id}/sharing-policy/", // DSX-WALK-COLLAB-03
  ]),
  // END COLLAB paths

  // BEGIN SRC paths (append only; include the two-tenant walk id)
  SRC: Object.freeze([
    // T-SRC paths go here after acceptance.
    // Served connected machines and local-run activity/control routes.
    "/model-hub/r4/connect/machines/", // DSX-WALK-SRC-01
    "/model-hub/r4/runs/{run_id}/activity/", // DSX-WALK-SRC-01
    "/model-hub/r4/runs/{run_id}/control/", // DSX-WALK-SRC-01
  ]),
  // END SRC paths
});

/** Every surface id an integration group has made real. */
export const madeRealSurfaceIds = (slots = MADE_REAL) =>
  new Set(Object.values(slots).flat());

/** Every DSX_PROTOTYPE path template an integration group has backed. */
export const madeRealPathTemplates = (slots = MADE_REAL_PATHS) =>
  new Set(Object.values(slots).flat());
