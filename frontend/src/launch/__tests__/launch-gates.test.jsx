import React from "react";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { render, renderHook, screen } from "src/utils/test-utils";
import { API_CONTRACT_EXCEPTIONS } from "src/api/contracts/api-contract-exceptions";
import {
  getContractedApiMethods,
  isContractedApiPath,
} from "src/api/contracts/api-surface";
import prototypePaths from "../__fixtures__/registry-prototype-paths-705.json";
import { SURFACE_BY_ID } from "../launchSurfaces";
import { isSurfaceShown, setLaunchOverrideForTest } from "../launchSwitch";
import { MADE_REAL, MADE_REAL_PATHS } from "../madeReal";
import { LAUNCH_HOLD_ROUTES } from "../launchHoldRoutes";
import {
  absentPathInterceptor,
  absentTemplateOf,
  absentTemplates,
  apiPathOf,
  CONTRACTED_PROTOTYPE_PATHS,
} from "../absentPathGuard";

// Launch-build tests run with the show-unreleased switch off, in the override
// (launchSwitch reads it) and in the export the product modules read.
const unreleased = vi.hoisted(() => ({ shown: false }));
vi.mock("../launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});

// L6 launch switch: the gates in the shown surfaces' own files. Each test
// turns a launch build on (the default: experimentsBasic OFF, no lane has
// made anything real) and checks the component or helper hides, fires no
// request, or keeps only the dev-honoured copy; then it checks a prototype
// build (override off) still has the full UI.

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "owner" }),
}));

const machinesCalls = [];
vi.mock("src/api/develop/r4", async (importOriginal) => ({
  // The real claim gate: the machines query follows the runners.connect claim.
  runnersConnectAvailable: (await importOriginal()).runnersConnectAvailable,
  r4Keys: { machines: () => ["r4", "machines"] },
  useConnectMachines: (opts) => {
    machinesCalls.push(opts);
    return { data: undefined, isLoading: false, isError: false };
  },
}));

const playground = vi.fn();
vi.mock("../../sections/develop-detail/Experiment/useEvalReadsOnRow", () => ({
  useEvalReadsOnRow: (...a) => {
    playground(...a);
    return { byEval: {}, isLoading: false };
  },
}));

// The jury controls' judge picker reads models and keys through its own
// providers. The shipped-state check renders the controls around a stand-in;
// with the switch off the controls return before the picker renders. The
// module's other exports stay real for the modules that import them.
vi.mock(
  "src/sections/evals/components/ModelSelector",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => <div data-testid="judge-model-picker" />,
  }),
);

const LAUNCH = {
  launch: true,
  showUnreleased: false,
  experimentsBasic: false,
  madeReal: [],
};
const BASIC = {
  launch: true,
  showUnreleased: false,
  experimentsBasic: true,
  madeReal: [],
};
// With unreleased parts shown: the same launch builds with showUnreleased on.
const SHIPPED = {
  launch: true,
  showUnreleased: true,
  experimentsBasic: false,
  madeReal: [],
};
const SHIPPED_BASIC = {
  launch: true,
  showUnreleased: true,
  experimentsBasic: true,
  madeReal: [],
};

// 748d add.4/4a: 450e7c72f11874b11d71c4879e9944c5c066eb49 backed splits.
// 6a40c258eb accepted saved grid views; their published paths now follow that
// claim through the same served-source proof. No generated contract is input.
// Existing split source pins remain unchanged. Saved-view source pins below
// bind views, serializers and routes at c2.5 triage head 3eaa8ce1.
const GRIDB_MADE_REAL = [
  {
    template: "/model-hub/datasets/{dataset_id}/splits/",
    owner: "dataset.splits",
    file: "futureagi/model_hub/views/dataset_splits.py",
    view: "DatasetSplitsView",
    operations: {
      get: [
        "    @validated_request(responses={200: DatasetSplitListResponseSerializer})",
        "    def get(self, request, dataset_id):",
      ].join("\n"),
      post: [
        "    @validated_request(",
        "        request_serializer=DatasetSplitWriteSerializer,",
        "        responses={200: DatasetSplitResponseSerializer},",
        "    )",
        "    def post(self, request, dataset_id):",
      ].join("\n"),
    },
  },
  {
    template: "/model-hub/datasets/{dataset_id}/splits/{split_id}/",
    owner: "dataset.splits",
    file: "futureagi/model_hub/views/dataset_splits.py",
    view: "DatasetSplitDetailView",
    operations: {
      patch: [
        "    @validated_request(",
        "        request_serializer=DatasetSplitPatchSerializer,",
        "        responses={200: DatasetSplitResponseSerializer},",
        "    )",
        "    def patch(self, request, dataset_id, split_id):",
      ].join("\n"),
      delete: [
        "    @validated_request(responses={200: DatasetSplitDeleteResponseSerializer})",
        "    def delete(self, request, dataset_id, split_id):",
      ].join("\n"),
    },
  },
  {
    template: "/model-hub/r3/saved-views/",
    owner: "dataset.savedViews",
    file: "futureagi/model_hub/views/dataset_views.py",
    view: "DatasetSavedViewsView",
    operations: {
      get: [
        "    @validated_request(",
        "        query_serializer=DatasetViewQuerySerializer,",
        "        responses={200: DatasetViewListResponseSerializer},",
        "    )",
        "    def get(self, request):",
      ].join("\n"),
      post: [
        "    @validated_request(",
        "        request_serializer=DatasetViewWriteSerializer,",
        "        responses={200: DatasetViewResponseSerializer},",
        "    )",
        "    def post(self, request):",
      ].join("\n"),
    },
  },
  {
    template: "/model-hub/r3/saved-views/{view_id}/",
    owner: "dataset.savedViews",
    file: "futureagi/model_hub/views/dataset_views.py",
    view: "DatasetSavedViewDetailView",
    operations: {
      delete: [
        "    @validated_request(responses={200: DatasetViewDeletedResponseSerializer})",
        "    def delete(self, request, view_id):",
      ].join("\n"),
    },
  },
];

// Templates a slot claim backs that left the prototype exceptions for the
// generated contract: the slot claims the owner and the path, so the guard
// does not refuse them, and the backend serves the route.
// `slot` is the claim's group in madeReal.js.
const CONTRACTED_MADE_REAL = [
  // DSX-WALK-RES-21: actual contracted templates, not the P0 target alias.
  {
    template: "/model-hub/datasets/{dataset_id}/rows/from-results/",
    prototypeTemplate:
      "/model-hub/datasets/{target_dataset_id}/rows/from-results/",
    owner: "exp.results.addToDataset",
    slot: "RES",
    view: "ResultsToDatasetView",
    file: "futureagi/model_hub/views/results_to_dataset.py",
    methods: ["post"],
    copyOperation: "dataset_rows_from_results",
  },
  {
    template: "/model-hub/datasets/new/rows/from-results/",
    prototypeTemplate:
      "/model-hub/datasets/{target_dataset_id}/rows/from-results/",
    owner: "exp.results.addToDataset",
    slot: "RES",
    view: "NewResultsToDatasetView",
    parent: "ResultsToDatasetView",
    file: "futureagi/model_hub/views/results_to_dataset.py",
    methods: ["post"],
    copyOperation: "dataset_new_rows_from_results",
  },
  {
    template: "/model-hub/datasets/{dataset_id}/results/",
    owner: "exp.results.addToDataset",
    prototypeOwner: "exp.results.matrix",
    slot: "RES",
    view: "DatasetResultsView",
    file: "futureagi/model_hub/views/dataset_results.py",
    methods: ["get"],
  },
  // DSX-WALK-RES-51: Summary analysis and both hosts' run/config reads.
  {
    template: "/model-hub/datasets/{dataset_id}/results/analysis/",
    owner: "exp.results.summary",
    slot: "RES",
    view: "ResultsAnalysisView",
    file: "futureagi/model_hub/views/results_analysis.py",
    methods: ["get"],
  },
  {
    template: "/model-hub/datasets/{dataset_id}/runs/",
    owner: "exp.results.summary",
    prototypeOwner: "palette.runs",
    slot: "RES",
    view: "ResultsRunsView",
    file: "futureagi/model_hub/views/results_runs.py",
    methods: ["get"],
  },
  {
    template: "/model-hub/datasets/{dataset_id}/rows/{row_id}/runs/",
    owner: "dataset.rowExtras.runs",
    slot: "RES",
    view: "DatasetRowRunsView",
    file: "futureagi/model_hub/views/row_runs.py",
    methods: ["get"],
  },
  // EXP-E2E-010: the workspace tag registry and an experiment's tags.
  {
    template: "/model-hub/tags/",
    owner: "dataset.collab.tags",
    slot: "COLLAB",
    view: "WorkspaceTagsView",
    file: "futureagi/model_hub/views/workspace_tags.py",
    methods: ["get", "post"],
  },
  {
    template: "/model-hub/tags/{tag_id}/",
    owner: "dataset.collab.tags",
    slot: "COLLAB",
    view: "WorkspaceTagDetailView",
    file: "futureagi/model_hub/views/workspace_tags.py",
    methods: ["patch", "delete"],
  },
  {
    template: "/model-hub/experiments/v2/{experiment_id}/tags/",
    owner: "dataset.collab.tags",
    slot: "COLLAB",
    view: "ExperimentTagsView",
    file: "futureagi/model_hub/views/workspace_tags.py",
    methods: ["put"],
  },
  // DSX-WALK-ORG-55: personal dataset stars already use the contract.
  {
    template: "/model-hub/datasets/{dataset_id}/star/",
    owner: "list.organize.star",
    slot: "ORG",
    view: "DatasetStarView",
    file: "futureagi/model_hub/views/dataset_stars.py",
    methods: ["post", "delete"],
  },
];

// Fail closed on source drift, including route shadowing, decorator removal,
// changed serializers or a different generator input. Re-review these pins
// with a source change, in that same commit; never refresh them blindly.
// The generator consumes @validated_request -> swagger_auto_schema, through
// openapi settings/URLconf, then the two frontend generators read Swagger.
// Re-reviewed at 708J 3e acting head 4bb9ac09c1 (int6 0d79f1240e was the last
// match). Each drift keeps both split routes, views and decorators unchanged:
// - model_hub/urls.py: additions only, after port 458296b468 (340a022c90's
//   version, baseline and experiment-run routes); none can match splits/.
//   Additions only: the project automation-rules router (25751ac1); none can
//   match splits/.
// - tfc/urls.py (c2.6: the c2.5 includes omega-hub/, omega-rollout/, webhooks/,
//   the "" agentcc.urls_mcp_wellknown mount and webhooks/ops/ are kept (main
//   6982d475), and upstream api/host-update-status/ is added after model-hub/,
//   which still resolves first): includes added after model-hub/ (340a022c90, 707d36ad53, via
//   458296b468), so model-hub/ still resolves first.
// - tfc/utils/api_contracts.py: 3defdf30fb (via 8381dd4cac) wraps only an
//   inferred 2xx; every split operation declares its 200, so stays as is.
//   The dev merge then adds EncodedInputDefaultInspector ahead of the default
//   field inspectors. It only rewrites the documented default of a string
//   field that declares swagger_empty_input_default; no split or saved-view
//   serializer or view declares one, so the four routes keep their schemas.
// - scripts/generate-openapi-schema.sh: 34d3b04ee9 (via fcb50b8bfe) exempts
//   only two retired personal-key definitions from the shrink guard.
const GRIDB_SOURCE_PINS = {
  // Saved views use the same route/schema chain as splits, with their own
  // exact view and serializer bytes. Existing split pins are not refreshed.
  "futureagi/model_hub/views/dataset_views.py":
    "641427a3650a395bb9a5b8edb10ec23f197510419c618aa6e53a00fff592083b",
  "futureagi/model_hub/serializers/dataset_views.py":
    "ccea879e9f27576ede98af248a0eba28e784b64ae951a07d85738c0807216af1",
  // ROWAPI-EXC-r3b: re-verified 458296b468 -> 62433e2695 hunk by hunk.
  // Added imports/routes cannot shadow splits; split bindings stay unchanged.
  // R6-TESTFIX: d10ac7b614ef adds only Results imports/routes; all four GRID
  // routes remain served and unshadowed. Per-route proof: PIN-PROOF-c.json.
  // Re-reviewed with the row runs read: it adds one import and one route,
  // datasets/<uuid:dataset_id>/rows/<uuid:row_id>/runs/, after the last
  // block. The four GRID routes' lines are unchanged and nothing added can
  // match them.
  // Re-reviewed with the tag routes (EXP-E2E-010): one T-COLLAB block after
  // the last block, importing three views from model_hub.views.workspace_tags
  // and adding tags/, tags/<uuid:tag_id>/ and
  // experiments/v2/<uuid:experiment_id>/tags/. No line above it changes, and
  // none of the three can match splits/ or r3/saved-views/.
  // Re-reviewed on the FA t35 line (DSX train 14eb200b): 23 added lines,
  // none removed. Three imports (PairwisePreferenceView,
  // ExternalRunEvaluationView, ExperimentCISummaryView) and four routes:
  // experiment-runs/<uuid:run_id>/evaluate/, experiments/v2/<uuid:experiment_id>/
  // pairwise/, .../pairwise/summary/ and .../ci-summary/. No existing line
  // changes, and none of the four can match splits/ or r3/saved-views/.
  // EVAL-E2E-083 adds only the scoped eval-template improve route and import;
  // it cannot shadow splits, saved views, or the existing agreement read.
  // Re-reviewed with the remote evaluator routes (REMOTE-E2E-001): one block
  // after T-EVALB, importing five views from model_hub.views.remote_eval and
  // adding five eval-templates/ routes. No line above it changes, and none of
  // the five can match splits/ or r3/saved-views/.
  // Re-pinned for the three pairwise judge imports and create/list,
  // detail and cancel routes after the summary evaluator routes; none of
  // these additions can match splits/ or r3/saved-views/.
  // The CI comment adds only its read-only sibling route and view import.
  // Re-pinned for the project automation-rules router and its import
  // (automation-rules 25751ac1): additions only; none can match splits/ or
  // r3/saved-views/.
  // Re-pinned for the dataset quick-tests route: one import and one route,
  // datasets/<uuid:dataset_id>/quick-tests/, after the last block. No line
  // above it changes, and it cannot match splits/ or r3/saved-views/.
  // Re-pinned for the dataset version resolve route and its view import: one
  // route added before the versions/<uuid:version_id>/ detail route. It
  // cannot match splits/ or r3/saved-views/.
  // Re-pinned for the evaluator version compare route and its VersionCompareView
  // import: one eval-templates/<uuid:template_id>/versions/compare/ route added
  // right after the version list route. It cannot match splits/ or
  // r3/saved-views/.
  // Re-pinned for the evaluator export and import routes and their two view
  // imports from model_hub.views.separate_evals: additions only, beside the
  // eval-templates/ detail route; none can match splits/ or r3/saved-views/.
  // Re-pinned for the custom model price history route (custom_models/<id>/
  // prices/) and its view import: an addition beside the custom_models/
  // routes; it can't match splits/ or r3/saved-views/.
  // r3/saved-views/. Re-pinned for the trace-runs route and its import (additions only; none can match splits/ or r3/saved-views/).
  // Re-pinned for the dataset experiment-trend route and its view import
  // (additions only; none can match splits/ or r3/saved-views/).
  // Re-pinned for the experiment schedule route and its view import
  // (additions only; none can match splits/ or r3/saved-views/).
  // Re-pinned for the sorted model_hub URL imports and its view import
  // (additions only; none can match splits/ or r3/saved-views/).
  // Re-pinned for the carry-over preview and Execute Custom Code routes and its view import
  // (additions only; none can match splits/ or r3/saved-views/).
  // Re-pinned for the version evaluations routes and their view imports: five
  // routes under version-evaluations/ (create, endpoint-origin, detail,
  // verdicts, cancel), additions only; none can match splits/ or r3/saved-views/.
  // Re-pinned for the frozen experiment results routes (E753-6): one import
  // block and two routes under experiments/v2/<uuid:experiment_id>/
  // frozen-results/ after the last block, wrapped by secure_dataset_routes.
  // Additions only; none can match splits/ or r3/saved-views/.
  "futureagi/model_hub/urls.py":
    "83a62f1c31eb8bd032572646c0a69ed1af078b7bdabdfed6c6ba38e48b338614",
  "futureagi/model_hub/views/dataset_splits.py":
    "71c8afd990543c1ee5f7eaa0039e17775eb08f16938c48a3e6c1089d3625f9f7",
  "futureagi/model_hub/serializers/dataset_splits.py":
    "cffc38ea0bf9ee7712a4e80bb4ebacf9e685f770b7669587b47c75656dd8b321",
  // Re-pinned for OME-429 get_operation_id: it returns a per-route id only
  // for a view declaring swagger_route_operation_ids; neither the split nor
  // the saved-view views declare it, so their operation ids are unchanged.
  "futureagi/tfc/utils/api_contracts.py":
    "b0d6a8c9bf6f177290a44b163105383517743b6a9b71781deb4f6309b8351497",
  // Re-pinned for 4047c9d06b31: connect/* routes were added after model-hub/,
  // so model-hub/ still resolves first and all split/saved-view routes stay unchanged.
  "futureagi/tfc/urls.py":
    "9d18aca1b7d6fb7f446b1f61825517973822e86485359883f0b3964ca6e177fa",
  "futureagi/tfc/openapi_urls.py":
    "50fa207ec3df9a6d264a3d3fb71926d2968209809b98a2b3be9943ffdaf3feaa",
  // ROWAPI-EXC-r3b: re-verified 509636133e -> 62433e2695 hunk by hunk.
  // Import ordering, predicate formatting and F44 list metadata preserve the
  // split contracts and ROOT_URLCONF; no split serializer reads the F44 flag.
  "futureagi/tfc/settings/openapi.py":
    "de9210b1b16b2ff3865fac1a2440bd69364de046870ae02762586051d9544e7d",
  "scripts/generate-openapi-schema.sh":
    "84e56ab192d26ad16ce4cb9531b2e38df82dcb58106f707adc214cad869496b2",
  "frontend/scripts/generate-api-surface-contract.mjs":
    "29efaefd7b625f73db6dc27d3c4f7e517f96b6fc3eef2757a5f1c502b5cf8a23",
  "frontend/scripts/generate-openapi-contract.mjs":
    "e8207300139b1606910e292413838e015d875fb26caa7905a416a8884e7ccd77",
};

const sha256 = (text) => createHash("sha256").update(text).digest("hex");
const escapeRe = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const PUBLISHED_VERSION_PATHS = [
  {
    template: "/model-hub/datasets/{dataset_id}/versions/",
    methods: ["get", "post"],
    owner: "dataset.versions",
    file: "futureagi/model_hub/views/dataset_versions.py",
    view: "DatasetVersionListView",
    served: {
      get: "    def get(self, request, dataset_id):",
      post: "    def post(self, request: Request, dataset_id: UUID) -> Response:",
    },
  },
  {
    // PATCH is the historical method; the current contract also serves GET.
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/",
    methods: ["patch"],
    owner: "dataset.versions",
    file: "futureagi/model_hub/views/dataset_versions.py",
    view: "DatasetVersionDetailView",
    served: {
      get: "    def get(self, request, dataset_id, version_id):",
      patch: "    def patch(self, request, dataset_id, version_id):",
    },
  },
];

// Independent accepted-path proofs. Jury and activity were never members of
// the historical method inventory below; keep that inventory's hash intact.
const ACCEPTED_CONTRACTED_PATHS = [
  ...PUBLISHED_VERSION_PATHS.map(({ template, owner, served }) => ({
    template,
    owner,
    slot: "GRID",
    methods: Object.keys(served),
  })),
  {
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
    owner: "dataset.versions",
    slot: "GRID",
    methods: ["get"],
  },
  {
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
    owner: "dataset.versions",
    slot: "GRID",
    methods: ["get"],
  },
  {
    template: "/model-hub/audit/",
    slot: "COLLAB",
    owner: "dataset.audit",
    methods: ["get"],
  },
  {
    template: "/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/",
    slot: "COLLAB",
    owner: "dataset.rowExtras.activity",
    methods: ["get"],
  },
  {
    template: "/model-hub/datasets/{dataset_id}/translate/",
    slot: "COLLAB",
    owner: "dataset.collab.translate",
    methods: ["get", "post"],
  },
  {
    template: "/model-hub/eval-templates/{template_id}/composite/jury/",
    slot: "EVAL",
    owner: "evals.jury",
    methods: ["get"],
  },
  {
    template: "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/",
    slot: "XP",
    owner: "exp.new.record",
    methods: ["post"],
  },
  {
    template:
      "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
    slot: "RES",
    owner: "exp.results.evalVersionImpact",
    methods: ["get"],
  },
];
const acceptedContractedTemplates = new Set(
  ACCEPTED_CONTRACTED_PATHS.map(({ template }) => template),
);

// Historical publications, retaining their original methods. Only the exact
// accepted templates above move out of the unclaimed/refused proof category.
const HISTORICAL_PROMOTED_PATHS = {
  // Keep the retired exceptions' original methods in the historical digest.
  "/model-hub/datasets/{dataset_id}/result-reviews/": ["post"],
  "/model-hub/experiments/v2/{experiment_id}/runs/": ["post"],
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/": [
    "get",
    "post",
  ],
  "/model-hub/datasets/imports/": ["post"],
  "/model-hub/datasets/imports/jobs/{job_id}/": ["get"],
  "/model-hub/datasets/query/": ["get"],
  "/model-hub/datasets/{dataset_id}/sources/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/": ["delete", "patch"],
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/": ["post"],
  "/model-hub/r4/connect/machines/": ["get"],
  "/model-hub/r4/runs/{run_id}/activity/": ["get"],
  "/model-hub/r4/runs/{run_id}/control/": ["post"],
  "/model-hub/datasets/{dataset_id}/corrections/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/": ["patch"],
  "/model-hub/annotation-queues/{queue_id}/invites/": ["get", "post"],
  "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/": [
    "delete",
    "patch",
  ],
  "/model-hub/review-links/{token}/": ["get"],
  "/model-hub/review-links/{token}/items/{item_id}/": ["get", "post"],
  "/model-hub/audit/": ["get"],
  "/model-hub/datasets/{dataset_id}/access/": ["get", "post", "put"],
  "/model-hub/datasets/{dataset_id}/assignments/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/": ["patch"],
  "/model-hub/datasets/{dataset_id}/best-of/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/classification/": ["get", "put"],
  "/model-hub/datasets/{dataset_id}/comments/": ["get"],
  "/model-hub/datasets/{dataset_id}/derived-metrics/": ["get", "put"],
  "/model-hub/datasets/{dataset_id}/result-columns/": ["get", "put"],
  "/model-hub/datasets/{dataset_id}/result-columns/values/": ["get"],
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/": [
    "delete",
    "patch",
  ],
  // The runs read is already counted in CONTRACTED_MADE_REAL, not here.
  "/model-hub/datasets/{dataset_id}/task-compare/": ["get"],
  "/model-hub/datasets/{dataset_id}/task-compare/review/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/translate/": ["get", "post"],
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/": ["get"],
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/": ["get"],
  "/model-hub/develops/{dataset_id}/add_expression_column/": ["post"],
  "/model-hub/eval-templates/{template_id}/versions/{version}/preview/": [
    "get",
  ],
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/": ["post"],
  "/model-hub/leaderboards/": ["get", "post"],
  "/model-hub/leaderboards/{leaderboard_id}/": ["delete", "get", "patch"],
  "/model-hub/r4/datasets/{dataset_id}/voice-summary/": ["get"],
  "/model-hub/r4/runs/{run_id}/paths/": ["get"],
  "/model-hub/results/match/": ["get"],
  "/model-hub/workspaces/{workspace_id}/sharing-policy/": ["get", "put"],
};

const PUBLISHED_UNCLAIMED = [
  {
    template: "/model-hub/datasets/{dataset_id}/baseline/",
    methods: ["put", "delete"],
    owner: "exp.results.matrix",
    file: "futureagi/model_hub/views/dataset_runs.py",
    view: "DatasetBaselineView",
    served: {
      get: "    def get(self, request: Request, dataset_id: UUID) -> Response:",
      put: "    def put(self, request: Request, dataset_id: UUID) -> Response:",
      delete:
        "    def delete(self, request: Request, dataset_id: UUID) -> Response:",
    },
  },
];

beforeEach(() => {
  machinesCalls.length = 0;
  playground.mockClear();
});
afterEach(() => setLaunchOverrideForTest(null));

describe("L6 absent-path guard", () => {
  it("refuses every DSX prototype path and only those", () => {
    const dsx = Object.entries(API_CONTRACT_EXCEPTIONS).filter(
      ([, m]) => m.reason === "dsx prototype (PRODUCT-SPEC §6.2)",
    );
    // 748d add.4: GRIDB made two templates real; pin the remaining exceptions.
    // 708J then published five templates (two now claimed): 78 -> 73.
    // 70306c2513: agreement uses the generated contract, leaving 72. The row
    // exception has a different reason, so it is outside the prototype count.
    // W96B moves the three Results GETs to explicit holds: 72 -> 69 exceptions.
    // Soft assertions still fail the test; 713's reverted-hunk arm records
    // each changed assertion instead of stopping at its first count mismatch.
    // The decision-model listing is now in the contract and moves to
    // CONTRACTED_PROTOTYPE_PATHS: 67 -> 66 exceptions, the inventory stays 83.
    // The row runs read is in the contract and claimed, so it leaves the
    // exceptions and the inventory, as the made-real matrix's templates did:
    // 66 -> 65 exceptions, 83 -> 82.
    // The three tag paths (EXP-E2E-010) did the same: 65 -> 62, 82 -> 79.
    // Another 17 published routes plus datasets/query move to the contracted prototype inventory.
    expect.soft(dsx).toHaveLength(18);
    // The inventory includes exceptions, contracted prototypes and explicit
    // holds. The three accepted Results GETs leave the hold inventory:
    // 79 -> 76. Copy is already a contracted prototype; the new target's
    // literal route was outside this union. No other path leaves it.
    const inventory = new Set([
      ...dsx.map(([template]) => template),
      ...CONTRACTED_PROTOTYPE_PATHS,
      ...LAUNCH_HOLD_ROUTES,
    ]);
    // 18 live exceptions plus 58 published prototypes; no Results holds remain.
    expect.soft(inventory.size).toBe(76);
    expect(
      inventory.has("/model-hub/experiments/v2/{experiment_id}/resume/"),
    ).toBe(true);
    const backed = new Set(Object.values(MADE_REAL_PATHS).flat());
    // 29 prior claims plus the 39 backend-proven served routes claimed for launch
    // (38 promoted contracted routes + dataset baseline). The five remote
    // evaluator paths (REMOTE-E2E-001) and /agentcc/decisions/models/ stay refused.
    expect(backed.size).toBe(68);
    expect(
      new Set(absentTemplates(API_CONTRACT_EXCEPTIONS, new Set())),
    ).toEqual(
      new Set([
        ...dsx.map(([template]) => template),
        ...CONTRACTED_PROTOTYPE_PATHS,
        ...LAUNCH_HOLD_ROUTES,
      ]),
    );
    expect(new Set(absentTemplates())).toEqual(
      new Set([
        ...[
          ...dsx.map(([template]) => template),
          ...CONTRACTED_PROTOTYPE_PATHS,
        ].filter((t) => !backed.has(t)),
        ...LAUNCH_HOLD_ROUTES,
      ]),
    );
    // Every currently claimed path bypasses the guard; unclaimed paths do not.
    for (const template of backed) {
      const url = template.replace(/\{[^}]+\}/g, "fixture-id");
      expect(absentTemplateOf(url), template).toBeNull();
    }
    [
      ["/model-hub/r4/connect/machines/", "/model-hub/r4/connect/machines/"],
      [
        "http://localhost:8100/model-hub/eval-templates/create-dag/",
        "/model-hub/eval-templates/create-dag/",
      ],
      // shared-edit(F69): Judge refinement is now claimed.
      [
        "/model-hub/eval-templates/t1/improve/",
        "/model-hub/eval-templates/{template_id}/improve/",
      ],
      [
        "/model-hub/eval-templates/t1/composite/jury/",
        "/model-hub/eval-templates/{template_id}/composite/jury/",
      ],
    ].forEach(([url, t]) =>
      expect(absentTemplateOf(url), url).toBe(backed.has(t) ? null : t),
    );
    // Unbacked, unserved, and unwalked prototype routes remain refused.
    [
      "/agentcc/decisions/models/",
      "/model-hub/eval-templates/create-remote/",
      "/model-hub/eval-templates/t1/remote/",
      "/model-hub/r4/connect/tokens/",
      "/model-hub/r4/runs/r1/simulate-upload/",
      "/model-hub/experiments/v2/e1/runs/r1/results/",
      "/model-hub/experiments/v2/e1/runs/r1/traces/",
    ].forEach((url) => expect(absentTemplateOf(url), url).not.toBeNull());
    // Backend-served claimed routes bypass the absent-path guard.
    [
      "/model-hub/datasets/d1/baseline/",
      "/model-hub/datasets/d1/classification/",
      "/model-hub/experiments/v2/e1/runs/",
      "/model-hub/datasets/d1/result-columns/",
      "/model-hub/datasets/d1/result-columns/values/",
      "/model-hub/datasets/d1/derived-metrics/",
      "/model-hub/develops/d1/add_expression_column/",
      "/model-hub/datasets/d1/runs/?page=1",
      "/model-hub/datasets/d1/results/",
      "/model-hub/datasets/d1/results/analysis/",
      "/model-hub/datasets/d1/rows/from-results/",
      "/model-hub/datasets/new/rows/from-results/",
      "/model-hub/develops/get-datasets/",
      "/model-hub/eval-playground/",
      "/model-hub/experiments/v2/",
      "/model-hub/experiments/v2/e1/rows/",
      "/accounts/get-user-profile-details/",
      // shared-edit(F69): The real read endpoint is no longer absent.
      "/model-hub/eval-templates/t1/agreement/",
    ].forEach((url) => expect(absentTemplateOf(url), url).toBeNull());
    expect(apiPathOf("/a/b?x=1")).toBe("/a/b/");
  });

  it("pins the live refused union without the accepted contracted paths", () => {
    const exceptions = Object.entries(API_CONTRACT_EXCEPTIONS)
      .filter(([, m]) => m.reason === "dsx prototype (PRODUCT-SPEC §6.2)")
      .map(([template]) => template);
    const backed = new Set(Object.values(MADE_REAL_PATHS).flat());
    // 748d add.2: dsx is the LIVE refused union, not the exception manifest.
    // Keep the 0341046c exact-set/slash block byte-identical below.
    const dsx = [
      ...new Set([
        ...[...exceptions, ...CONTRACTED_PROTOTYPE_PATHS].filter(
          (template) => !backed.has(template),
        ),
        ...LAUNCH_HOLD_ROUTES,
      ]),
    ].map((template) => [template]);
    // 76 inventoried templates minus 58 claimed paths leave 18 refused routes
    // (17 unserved/unwalked exceptions + /agentcc/decisions/models/).
    const improve = "/model-hub/eval-templates/{template_id}/improve/";
    expect(backed.has(improve)).toBe(true);
    const remote = [
      "/model-hub/eval-templates/create-remote/",
      "/model-hub/eval-templates/{template_id}/remote/",
      "/model-hub/eval-templates/remote/test/",
      "/model-hub/eval-templates/{template_id}/remote/score-run/",
      "/model-hub/eval-templates/remote/jobs/{job_id}/",
    ];
    expect(remote.filter((template) => backed.has(template))).toEqual([]);
    const claimedPromotedCount =
      Object.keys(HISTORICAL_PROMOTED_PATHS).filter(
        (template) =>
          !acceptedContractedTemplates.has(template) && backed.has(template),
      ).length +
      PUBLISHED_UNCLAIMED.filter(({ template }) => backed.has(template)).length;
    expect(claimedPromotedCount).toBe(39);
    expect.soft(dsx).toHaveLength(18);
    for (const { template } of ACCEPTED_CONTRACTED_PATHS)
      expect(dsx).not.toContainEqual([template]);
    // The 82 live proofs comprise 18 refusals, 24 prior accepted served routes,
    // 39 claimed promoted/baseline served routes, and the claimed improve route.
    expect
      .soft({
        meetsFloor: dsx.length >= 18,
        accountedLiveCount:
          dsx.length +
          GRIDB_MADE_REAL.length +
          CONTRACTED_MADE_REAL.length +
          ACCEPTED_CONTRACTED_PATHS.length +
          claimedPromotedCount +
          Number(backed.has(improve)) +
          remote.filter((template) => backed.has(template)).length,
      })
      .toEqual({ meetsFloor: true, accountedLiveCount: 82 });
    expect(absentTemplates()).toHaveLength(dsx.length);
    expect(absentTemplates().sort()).toEqual(dsx.map(([path]) => path).sort());
    dsx.forEach(([template]) => {
      const url = template.replace(/\{[^}]+\}/g, "fixture-id");
      for (const path of [
        url.replace(/\/$/, ""),
        `${url.replace(/\/$/, "")}/`,
      ]) {
        expect(absentTemplateOf(path), path).toBe(template);
      }
    });
  });

  it.each(ACCEPTED_CONTRACTED_PATHS)(
    "allows the accepted contracted path $template only with its backing claim",
    ({ template, slot, owner, methods }) => {
      expect(SURFACE_BY_ID[owner].madeRealBy).toBe(slot);
      expect(prototypePaths.owners[template]).toContain(owner);
      expect(MADE_REAL[slot]).toContain(owner);
      expect(MADE_REAL_PATHS[slot]).toContain(template);
      expect(CONTRACTED_PROTOTYPE_PATHS).toContain(template);
      expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(template);
      expect(getContractedApiMethods(template)).toEqual(methods);
      expect(absentTemplates()).not.toContain(template);
      const withoutPath = new Set(Object.values(MADE_REAL_PATHS).flat());
      withoutPath.delete(template);
      expect(absentTemplates(API_CONTRACT_EXCEPTIONS, withoutPath)).toContain(
        template,
      );
      const url = template.replace(/\{[^}]+\}/g, "fixture-id");
      for (const path of [url, url.replace(/\/$/, "")]) {
        expect(absentTemplateOf(path)).toBeNull();
        for (const method of methods) {
          const config = { url: path, method };
          expect(absentPathInterceptor(config)).toBe(config);
        }
      }
    },
  );

  it("accounts for every original exception with a refusal or made-real proof", () => {
    const entries = Object.entries(API_CONTRACT_EXCEPTIONS);
    const isDsx = ([, meta]) =>
      meta.reason === "dsx prototype (PRODUCT-SPEC §6.2)";
    // The gateway console group, the two bulk-export routes, the export
    // schedule POST, the two OTLP forwarding routes and the three project
    // automation-rules routes are covered in api-surface.test.js.
    // The row read now belongs to the generated contract, not this manifest.
    // Every other non-prototype, non-gateway exception must still fail here.
    expect(
      entries
        .filter((entry) => !isDsx(entry))
        .filter(
          ([template, meta]) =>
            (meta.group !== "agentcc" || !template.startsWith("/agentcc/")) &&
            (meta.group !== "tracer" ||
              !(
                template.startsWith("/tracer/bulk-exports/") ||
                template === "/tracer/export-schedules/" ||
                (template.startsWith("/tracer/project/") &&
                  template.includes("/otlp-forwarding/"))
              )) &&
            (meta.group !== "model-hub" ||
              !(
                template.startsWith("/model-hub/projects/") &&
                template.includes("/automation-rules/")
              )),
        )
        .map(([template]) => template),
    ).toEqual([]);
    const exceptions = entries
      .filter(isDsx)
      .map(([template, { methods }]) => [template, [...methods].sort()]);
    const madeReal = [
      ...GRIDB_MADE_REAL.map(({ template, operations }) => [
        template,
        Object.keys(operations).sort(),
      ]),
      ...CONTRACTED_MADE_REAL.map(({ template, methods }) => [
        template,
        [...methods].sort(),
      ]),
    ];
    // Preserve the historical methods, regardless of current claim status.
    const published = [...PUBLISHED_VERSION_PATHS, ...PUBLISHED_UNCLAIMED].map(
      ({ template, methods }) => [template, [...methods].sort()],
    );
    const held = LAUNCH_HOLD_ROUTES.map((template) => [template, ["get"]]);
    const promoted = Object.entries(HISTORICAL_PROMOTED_PATHS).map(
      ([template, methods]) => [template, [...methods].sort()],
    );
    const claimedPromoted = promoted.filter(
      ([template]) => !acceptedContractedTemplates.has(template),
    );
    // All 38 remaining promoted contracted routes are backend-served and claimed.
    expect(claimedPromoted).toHaveLength(38);
    const allBacked = new Set(Object.values(MADE_REAL_PATHS).flat());
    for (const [template, methods] of claimedPromoted) {
      expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(template);
      // Publication adds the reviews read without changing the historical pin.
      const publishedMethods =
        template === "/model-hub/datasets/{dataset_id}/result-reviews/"
          ? ["get", "post"]
          : methods;
      expect(getContractedApiMethods(template)).toEqual(publishedMethods);
      expect(allBacked.has(template), template).toBe(true);
      expect(absentTemplates()).not.toContain(template);
      const url = template.replace(/\{[^}]+\}/g, "fixture-id");
      expect(absentTemplateOf(url)).toBeNull();
      // Removing the path claim re-engages the absent-path guard.
      const withoutPath = new Set(allBacked);
      withoutPath.delete(template);
      expect(
        absentTemplates(API_CONTRACT_EXCEPTIONS, withoutPath),
      ).toContain(template);
    }
    const accounted = [
      ...exceptions,
      ...madeReal,
      ...published,
      ...held,
      ...promoted,
    ].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    // 18 exceptions + 14 made-real proofs + 3 prior publications + 44 promoted.
    expect(accounted).toHaveLength(79);
    // Each of the 79 historical method inventories belongs to one unique path.
    expect(new Set(accounted.map(([template]) => template)).size).toBe(79);
    // 450e7c72f1's parent inventory minus agreement (70306c2513, generated
    // contract): 66 prototype + 4 GRID + 3 published-unclaimed + 3 held GETs.
    // The contracted row read stays outside this prototype inventory.
    // The decision-model listing left the exceptions for the contract (the
    // guard refuses it through CONTRACTED_PROTOTYPE_PATHS): 77 -> 76.
    // The row runs read left the exceptions for the contract and is accounted
    // by its made-real proof instead (65 prototype + 5 made real), so the
    // total and the digest stay. The three tag paths did the same with the
    // same methods (62 prototype + 8 made real): total and digest stay.
    // Star adds its existing POST/DELETE contract to the served proofs:
    // 62 prototype + 9 made real + 3 published + 3 held = 77.
    // The three Results GETs move from holds to made-real, unchanged.
    // Both copy POST templates add served proofs: 62 + 14 + 3 = 79.
    // A count alone misses a same-size swap, so retain the exact pin.
    expect(sha256(JSON.stringify(accounted))).toBe(
      "e9f0694bad7ceb47760832d4607b1ffd24a20b7a68a50d151f913f0638b3866b",
    );
  });

  it.each(GRIDB_MADE_REAL)(
    "GRID-made-real $template resolves to a served source-contract route",
    ({ template, owner, file, view, operations }) => {
      expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(template);
      expect(prototypePaths.owners[template]).toEqual([owner]);
      expect(SURFACE_BY_ID[owner]).toMatchObject({
        ships: "shown",
        madeRealBy: "GRID",
      });
      expect(MADE_REAL.GRID).toContain(owner);
      if (CONTRACTED_PROTOTYPE_PATHS.includes(template)) {
        expect(MADE_REAL_PATHS.GRID).toContain(template);
      }
      const fixtureId = "11111111-1111-4111-8111-111111111111";
      const url = template.replace(/\{[^}]+\}/g, fixtureId);
      expect(absentTemplateOf(url.slice(0, -1)), template).toBeNull();
      expect(absentTemplateOf(url), template).toBeNull();

      const source = Object.fromEntries(
        Object.entries(GRIDB_SOURCE_PINS).map(([path, digest]) => {
          const text = readFileSync(resolve(process.cwd(), "..", path), "utf8");
          expect(sha256(text), path).toBe(digest);
          return [path, text];
        }),
      );
      expect(source["futureagi/tfc/urls.py"]).toContain(
        'path("model-hub/", include("model_hub.urls"))',
      );
      expect(source["futureagi/tfc/openapi_urls.py"]).toContain(
        "urlpatterns = list(runtime_urlpatterns)",
      );
      expect(source["futureagi/tfc/settings/openapi.py"]).toContain(
        'ROOT_URLCONF = "tfc.openapi_urls"',
      );
      const route = template
        .slice("/model-hub/".length)
        .replace(/\{([^}]+)\}/g, "<uuid:$1>");
      const urls = source["futureagi/model_hub/urls.py"];
      expect(urls.split(`"${route}",`), route).toHaveLength(2);
      expect(urls).toMatch(
        new RegExp(`"${escapeRe(route)}",\\s+${view}\\.as_view\\(\\),`),
      );
      const views = source[file];
      const classHeader = `class ${view}(APIView):\n`;
      expect(views.split(classHeader)).toHaveLength(2);
      const classBody = views.split(classHeader)[1].split("\nclass ")[0];
      expect(Object.keys(operations).length).toBeGreaterThan(0);
      // Preserve the complete served-method census when a published route
      // becomes claimed, and pin each exact validated serializer declaration.
      expect(
        [...classBody.matchAll(/^ {4}def (get|post|put|patch|delete)\(/gm)]
          .map(([, method]) => method)
          .sort(),
      ).toEqual(Object.keys(operations).sort());
      for (const [method, declaration] of Object.entries(operations)) {
        expect(declaration).toContain(`def ${method}(self, request`);
        expect(declaration).toContain("@validated_request(");
        expect(classBody, `${template} ${method}`).toContain(declaration);
      }
      expect(source["futureagi/tfc/utils/api_contracts.py"]).toContain(
        "return swagger_auto_schema(**swagger_options)(wrapper)",
      );
    },
  );

  it.each(CONTRACTED_MADE_REAL)(
    "contracted made-real $template is claimed with its owner, served and not refused",
    ({
      template,
      owner,
      slot,
      view,
      file,
      methods,
      prototypeTemplate = template,
      prototypeOwner = owner,
      parent = "APIView",
      copyOperation,
    }) => {
      expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(template);
      expect(isContractedApiPath(template)).toBe(true);
      expect([...getContractedApiMethods(template)].sort()).toEqual(
        [...methods].sort(),
      );
      expect(prototypePaths.owners[prototypeTemplate]).toEqual([
        prototypeOwner,
      ]);
      expect(SURFACE_BY_ID[owner]).toMatchObject({
        ships: "shown",
        madeRealBy: slot,
      });
      expect(MADE_REAL[slot]).toContain(owner);
      expect(MADE_REAL_PATHS[slot]).toContain(template);
      const fixtureId = "11111111-1111-4111-8111-111111111111";
      const url = template.replace(/\{[^}]+\}/g, fixtureId);
      expect(absentTemplateOf(url.slice(0, -1)), template).toBeNull();
      expect(absentTemplateOf(url), template).toBeNull();
      expect(absentTemplates()).not.toContain(template);
      const read = (path) =>
        readFileSync(resolve(process.cwd(), "..", path), "utf8");
      const route = template
        .slice("/model-hub/".length)
        .replace(/\{([^}]+)\}/g, "<uuid:$1>");
      const urls = read("futureagi/model_hub/urls.py");
      expect(urls.split(`"${route}",`), route).toHaveLength(2);
      expect(urls).toMatch(
        new RegExp(`"${escapeRe(route)}",\\s+${view}\\.as_view\\(\\),`),
      );
      const views = read(file);
      const classHeader = `class ${view}(${parent}):\n`;
      expect(views.split(classHeader)).toHaveLength(2);
      const classBody = views.split(classHeader)[1].split("\nclass ")[0];
      expect(
        [...classBody.matchAll(/^ {4}def (get|post|put|patch|delete)\(/gm)]
          .map(([, method]) => method)
          .sort(),
      ).toEqual([...methods].sort());
      if (copyOperation) {
        expect(classBody).toContain(`@_copy_contract("${copyOperation}")`);
        const decorator = views
          .split("def _copy_contract(operation_id):\n")[1]
          .split("\nclass ")[0];
        expect(decorator).toContain("return validated_request(");
        expect(decorator).toContain("operation_id=operation_id,");
        expect(decorator).toContain("reject_unknown_fields=True,");
        expect(classBody).toContain(
          view === "NewResultsToDatasetView"
            ? 'return self._copy(request, "new")'
            : "return self._copy(request, dataset_id)",
        );
      } else {
        expect(classBody).toContain("@validated_request(");
      }
    },
  );

  it.each([...PUBLISHED_VERSION_PATHS, ...PUBLISHED_UNCLAIMED])(
    "published $template has a served schema and a registered owner",
    ({ template, methods, owner, file, view, served }) => {
      expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(template);
      expect(methods.length).toBeGreaterThan(0);
      const read = (path) =>
        readFileSync(resolve(process.cwd(), "..", path), "utf8");
      const urls = read("futureagi/model_hub/urls.py");
      const route = template
        .slice("/model-hub/".length)
        .replace(/\{([^}]+)\}/g, "<uuid:$1>");
      expect(urls.split(`"${route}",`), route).toHaveLength(2);
      expect(urls).toMatch(
        new RegExp(`"${escapeRe(route)}",\\s+${view}\\.as_view\\(\\),`),
      );
      const views = read(file);
      const classHeader = `class ${view}(APIView):\n`;
      expect(views.split(classHeader)).toHaveLength(2);
      const classBody = views.split(classHeader)[1].split("\nclass ")[0];
      // Every HTTP method the view defines, each published by the generator.
      expect(
        [...classBody.matchAll(/^ {4}def (get|post|put|patch|delete)\(/gm)]
          .map(([, method]) => method)
          .sort(),
      ).toEqual(Object.keys(served).sort());
      for (const [method, declaration] of Object.entries(served)) {
        expect(declaration).toContain(`def ${method}(self, request`);
        const at = classBody.indexOf(`${declaration}\n`);
        expect(at, `${template} ${method}`).toBeGreaterThan(-1);
        const head = classBody.slice(0, at);
        expect(
          head.slice(head.lastIndexOf("\n    def ") + 1),
          `${template} ${method}`,
        ).toContain("@validated_request(");
      }
      // The registered surface ships shown, claimed or not; the results grid
      // (owner of the baseline read) still waits for its slot's claim.
      expect(prototypePaths.owners[template]).toEqual([owner]);
      expect(SURFACE_BY_ID[owner]).toMatchObject({
        ships: owner === "exp.results.matrix" ? "hidden" : "shown",
      });
    },
  );

  it.each(PUBLISHED_UNCLAIMED)(
    "published baseline $template is released by its slot claim and refused without it",
    ({ template, owner }) => {
      expect(Object.values(MADE_REAL).flat()).toContain(owner);
      expect(Object.values(MADE_REAL_PATHS).flat()).toContain(template);
      expect.soft(CONTRACTED_PROTOTYPE_PATHS).toContain(template);
      const url = template.replace(/\{[^}]+\}/g, "fixture-id");
      for (const path of [url.slice(0, -1), url]) {
        expect(absentTemplateOf(path), path).toBeNull();
      }
      const withoutPath = new Set(Object.values(MADE_REAL_PATHS).flat());
      withoutPath.delete(template);
      expect(
        absentTemplates(API_CONTRACT_EXCEPTIONS, withoutPath),
      ).toContain(template);
    },
  );

  it("rejects a refused request before the network, 404-shaped", async () => {
    const cfg = { url: "/model-hub/r4/connect/tokens/", method: "get" };
    await expect(absentPathInterceptor(cfg)).rejects.toMatchObject({
      launchAbsent: "/model-hub/r4/connect/tokens/",
      response: { status: 404 },
    });
    expect(window.__dsxLaunchAbsent.at(-1)).toMatchObject({ method: "GET" });
    const decisionCfg = { url: "/agentcc/decisions/models/", method: "get" };
    await expect(absentPathInterceptor(decisionCfg)).rejects.toMatchObject({
      launchAbsent: "/agentcc/decisions/models/",
      response: { status: 404 },
    });
    const ok = { url: "/model-hub/develops/get-datasets/" };
    expect(absentPathInterceptor(ok)).toBe(ok);
  });
});

describe("L6 gates in shown surfaces", () => {
  it("Run on these rows: absent while experimentsBasic is OFF, shown once it is ON", async () => {
    const { default: RunOnRowsButton } = await import(
      "src/sections/common/RunSources/RunOnRowsButton"
    );
    const { QueryClient, QueryClientProvider } = await import(
      "@tanstack/react-query"
    );
    const withQuery = (ui) => (
      <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
    );
    const rows = withQuery(
      <RunOnRowsButton
        datasetId="d1"
        rowIds={["r1", "r2"]}
        label="Re-test these rows"
        variant="toastAction"
      />,
    );
    // The rows door ships shown but follows the experiments flag: absent
    // while experimentsBasic is OFF, present once it is ON.
    setLaunchOverrideForTest(LAUNCH);
    const { container, unmount } = render(rows);
    expect(container.innerHTML).toBe("");
    unmount();
    setLaunchOverrideForTest(BASIC);
    const shownRows = render(rows);
    expect(
      screen.getByRole("button", { name: "Re-test these rows" }),
    ).toBeTruthy();
    shownRows.unmount();
    // Positive control: the same flag shows the door that picks no rows.
    render(
      withQuery(
        <RunOnRowsButton
          source="prompt"
          label="Run on a dataset…"
          variant="toastAction"
        />,
      ),
    );
    expect(
      screen.getByRole("button", { name: "Run on a dataset…" }),
    ).toBeTruthy();
    // A prototype build keeps the rows door.
    setLaunchOverrideForTest(null);
    render(rows);
    expect(
      screen.getByRole("button", { name: "Re-test these rows" }),
    ).toBeTruthy();
  });

  // J09 REVISED / 767: preserve the classic prompt-create door, not the kinds menu.
  it("New experiment remains visible in a launch build", async () => {
    const { default: NewExperimentButton } = await import(
      "src/sections/develop-detail/Experiment/NewExperimentButton"
    );
    setLaunchOverrideForTest(LAUNCH);
    const { QueryClient, QueryClientProvider } = await import(
      "@tanstack/react-query"
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <NewExperimentButton />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeVisible();
    expect(screen.queryByTestId("new-experiment-kinds")).toBeNull();
    client.clear();
  });

  it("wiz:reads-table renders nothing and never calls eval-playground", async () => {
    const { default: ReadsOnSampleTable } = await import(
      "src/sections/develop-detail/Experiment/StepperComponentExperiment/ReadsOnSampleTable"
    );
    // The table ships shown but follows the experiments flag, so it renders
    // nothing (and reads nothing) while experimentsBasic is OFF.
    setLaunchOverrideForTest(LAUNCH);
    const { container } = render(
      <ReadsOnSampleTable
        control={{}}
        sampleRow={{ row_id: "r1" }}
        datasetId="d1"
      />,
    );
    expect(container.innerHTML).toBe("");
    expect(playground).not.toHaveBeenCalled();
    setLaunchOverrideForTest(BASIC);
    expect(isSurfaceShown("exp.new.readsTable")).toBe(true);
  });

  it("r4/connect: no machines query and no poll in a launch build", async () => {
    const { useMachines } = await import(
      "src/sections/common/Connect/useConnect"
    );
    setLaunchOverrideForTest(LAUNCH);
    renderHook(() => useMachines({ enabled: true }));
    expect(machinesCalls.at(-1)).toMatchObject({ enabled: false });
    expect(machinesCalls.at(-1).poll).toBeUndefined();
    setLaunchOverrideForTest(null);
    renderHook(() => useMachines());
    expect(machinesCalls.at(-1)).toMatchObject({ enabled: true, poll: 5000 });
  });

  it("W7: Decision tree, Agreement and jury controls ship shown while unwalked Remote scorer stays hidden", async () => {
    const { typedTabsOf, hasTypedDetail } = await import(
      "src/sections/evals/types/typedViews"
    );
    const { default: AgreementTab } = await import(
      "src/sections/evals/alignment/AgreementTab"
    );
    const { default: CompositeChildControls } = await import(
      "src/sections/evals/types/CompositeChildControls"
    );
    const types = [
      { value: "dag", label: "Decision tree" },
      { value: "remote", label: "Remote scorer" },
    ];
    setLaunchOverrideForTest(LAUNCH);
    expect(typedTabsOf(types).map((t) => t.value)).toEqual(["dag"]);
    expect(hasTypedDetail("dag")).toBe(true);
    expect(hasTypedDetail("remote")).toBe(false);
    expect(AgreementTab.ready).toBe(true);
    const { container } = render(
      <CompositeChildControls
        child={{ child_id: "c1", kind: "eval", seat: 1 }}
        rows={[]}
        onChildrenChange={() => {}}
      />,
    );
    expect(container.innerHTML).not.toBe("");
    // A prototype build keeps them where their editors are real.
    setLaunchOverrideForTest(null);
    expect(typedTabsOf(types).map((t) => t.value)).toContain("remote");
  });

  it("Copy request id shows only for an id the browser can read", async () => {
    const { default: ErrorState } = await import(
      "src/sections/common/ux/ErrorState"
    );
    setLaunchOverrideForTest(LAUNCH);
    const { unmount } = render(<ErrorState error={{ requestId: "body-id" }} />);
    expect(screen.queryByText("Request id")).toBeNull();
    unmount();
    setLaunchOverrideForTest({ ...LAUNCH, madeReal: ["errors.requestId"] });
    render(
      <ErrorState
        error={{ response: { headers: { "x-request-id": "hdr-1" } } }}
      />,
    );
    expect(screen.getByText("Request id")).toBeTruthy();
  });

  it("?add=production opens the production door in a launch build", async () => {
    const { addParamAction } = await import(
      "src/sections/develop-detail/DataTab/dataAccessGate"
    );
    const args = {
      addParam: "production",
      datasetId: "d1",
      can: { edit: true },
    };
    setLaunchOverrideForTest(LAUNCH);
    expect(addParamAction(args)).toMatchObject({ kind: "open" });
    setLaunchOverrideForTest(null);
    expect(addParamAction(args)).toMatchObject({ kind: "open" });
  });

  it("the palette drops hidden verbs, hidden links and hidden recents, and keeps shown ones", async () => {
    const { registeredCommands, launchCommandShown } = await import(
      "src/sections/common/CommandPalette/commandRegistry"
    );
    setLaunchOverrideForTest(LAUNCH);
    const sources = {
      header: [
        {
          id: "dataset.newExperiment",
          label: "Run an experiment on this dataset",
        },
        { id: "dataset.auditLog", label: "Open the dataset's audit log" },
        { id: "dataset.copyId", label: "Copy dataset id" },
        { id: "dataset.share", label: "Share" },
      ],
      runs: [
        {
          id: "run.r1",
          label: "#1A",
          href: "/dashboard/develop/experiment/e1/data",
        },
        {
          id: "go.leaderboards",
          label: "Go to Leaderboards",
          href: "/dashboard/develop/leaderboards",
        },
        {
          id: "x.addProd",
          label: "Add",
          href: "/dashboard/develop/d1?tab=data&add=production",
        },
      ],
    };
    expect(registeredCommands(sources).map((c) => c.id)).toEqual([
      "dataset.auditLog",
      "dataset.copyId",
      "dataset.share",
      "x.addProd",
    ]);
    expect(launchCommandShown({ id: "help.glossary" })).toBe(true);
    expect(launchCommandShown({ id: "help.shortcuts" })).toBe(true);
    setLaunchOverrideForTest(null);
    expect(registeredCommands(sources)).toHaveLength(7);
  });

  it("shortcuts: the sheet and the key handler skip hidden actions and keep shown ones", async () => {
    const { actionForEvent, shortcutRows } = await import("src/utils/keymap");
    setLaunchOverrideForTest(LAUNCH);
    expect(actionForEvent({ key: "h" }, "grid")).toBe("history");
    expect(actionForEvent({ key: "f" }, "grid")).toBe("filter");
    expect(shortcutRows("results")).toEqual([]);
    expect(shortcutRows("leaderboard")).toEqual([]);
    expect(shortcutRows("grid").map((r) => r.action)).toContain("history");
    expect(shortcutRows("row").map((r) => r.action)).toContain("saveVersion");
    setLaunchOverrideForTest(null);
    expect(actionForEvent({ key: "h" }, "grid")).toBe("history");
  });

  it("the shortcut sheet has a Glossary tab and is named for it", async () => {
    const { default: ShortcutSheet } = await import(
      "src/sections/common/RowPanel/ShortcutSheet"
    );
    setLaunchOverrideForTest(LAUNCH);
    const launch = render(
      <ShortcutSheet open onClose={() => {}} surface="grid" tab="glossary" />,
    );
    const dialog = screen.getByRole("dialog");
    // Opened on the Glossary tab, the dialog is named for it.
    expect(dialog).toHaveAccessibleName(/glossary/i);
    expect(screen.getByRole("tab", { name: "Glossary" })).toBeInTheDocument();
    launch.unmount();
    setLaunchOverrideForTest(null);
    render(
      <ShortcutSheet open onClose={() => {}} surface="grid" tab="shortcuts" />,
    );
    expect(screen.getByRole("tab", { name: "Glossary" })).toBeInTheDocument();
  });

  it("the source picker offers Prompt and Agent harness only while experimentsBasic is OFF, and its copy says so", async () => {
    const catalog = await import("src/sections/common/RunSources/catalog");
    setLaunchOverrideForTest(LAUNCH);
    expect(catalog.cardsForKind("rows").map((c) => c.id)).toEqual([
      "prompt",
      "harness",
    ]);
    expect(catalog.STEP1_COPY.disambiguation).not.toMatch(/A2A|MCP|endpoint/);
    expect(catalog.STEP1_COPY.searchPlaceholder(9)).toBe(
      "Search prompts and models",
    );
    expect(catalog.stepWayNames()).toEqual(["Prompt", "Agent harness"]);
    expect(catalog.searchCatalog("http")).toEqual([]);
    expect(catalog.kindRecommendation("task_suite").reason).not.toMatch(
      /agent graph/,
    );
    // With experimentsBasic ON the picker's other sources ship shown.
    setLaunchOverrideForTest(BASIC);
    expect(catalog.cardsForKind("rows").map((c) => c.id)).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
    ]);
    setLaunchOverrideForTest(null);
    expect(catalog.cardsForKind("rows").map((c) => c.id)).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
    ]);
  });

  it("the cell menu has comment, assign, translate and split items", async () => {
    const { buildCellContextMenu } = await import(
      "src/sections/develop-detail/DataTab/DataGrid/gridContextMenu"
    );
    const noop = () => {};
    const handlers = {
      filterTo: noop,
      exclude: noop,
      showAllIn: noop,
      openRow: noop,
      copyValue: noop,
      copyRowLink: noop,
      addToQueue: noop,
      toggleSplit: noop,
      manageSplits: noop,
      commentOnRow: noop,
      assignRow: noop,
      translateCell: noop,
    };
    const params = {
      value: "hello there",
      node: { data: { row_id: "r1", row_meta: {} } },
      column: {
        getColId: () => "c1",
        getColDef: () => ({ col: { id: "c1" }, dataType: "text" }),
      },
    };
    const names = () =>
      buildCellContextMenu(params, {
        splits: [{ id: "s1", name: "hard" }],
        handlers,
      })
        .filter((i) => i !== "separator")
        .map((i) => i.name);
    setLaunchOverrideForTest(LAUNCH);
    const launch = names();
    ["Comment on row", "Assign row to…", "Assign split"].forEach((n) =>
      expect(launch, n).toContain(n),
    );

    expect(launch).toContain("Open row");
    expect(launch).toContain("Copy row link");
    setLaunchOverrideForTest(null);
    const proto = names();
    ["Comment on row", "Assign row to…", "Assign split"].forEach((n) =>
      expect(proto, n).toContain(n),
    );
    // Translate offers itself the same way in a launch build and a prototype.
    expect(launch.some((n) => /^Translate/.test(n))).toBe(
      proto.some((n) => /^Translate/.test(n)),
    );
  });

  it("the grid footer never points at hidden experiments", async () => {
    const { dataHelpText, dataFooterParts } = await import(
      "src/sections/develop-detail/DataTab/DataGrid/dataHelp"
    );
    setLaunchOverrideForTest(LAUNCH);
    const help = dataHelpText({ kind: "rows", total: 3, columns: [] });
    expect(help.lead).toBe("3 rows.");
    expect(JSON.stringify(help)).not.toMatch(/experiment/i);
    expect(dataFooterParts({ kind: "rows", total: 3, columns: [] }).each).toBe(
      "",
    );
    setLaunchOverrideForTest(BASIC);
    expect(dataHelpText({ kind: "rows", total: 3, columns: [] }).lead).toMatch(
      /to run experiments/,
    );
  });

  it("the Row view, its header and the toolbar read the switch for each door", async () => {
    const read = (p) => readFileSync(resolve(process.cwd(), p), "utf8");
    const dir = "src/sections/develop-detail/";
    const rowView = read(`${dir}DataTab/DatapointDrawerV2/RowView.jsx`);
    expect(rowView).toMatch(/isSurfaceShown\("dataset\.rowExtras\.runs"\)/);
    expect(rowView).toMatch(/\.filter\(\(t\) => isRowTabShown\(t\.value\)\)/);
    const header = read(`${dir}DataTab/DatapointDrawerV2/RowViewHeader.jsx`);
    expect(header).toMatch(
      /canEdit && isSurfaceShown\("dataset\.splits"\) && \(\s*<AddSplitChip/,
    );
    expect(header).toMatch(
      /isSurfaceShown\("dataset\.collab\.comments"\) \|\|\s*isSurfaceShown\("dataset\.collab\.assignments"\)\) && \(\s*<RowCollabPills/,
    );
    // The expression filter is the Filter panel's Expression mode.
    const left = read(`${dir}DevelopBarRightSection/DevelopBarLeftSection.jsx`);
    expect(left).not.toMatch(/<ExpressionFilterButton/);
    const filterBox = read(`${dir}DataTab/DevelopFilters/DevelopFilterBox.jsx`);
    expect(filterBox).toMatch(
      /isSurfaceShown\("dataset\.filtersSystem\.expressions"\) &&\s*expression\.available/,
    );
    const right = read(
      `${dir}DevelopBarRightSection/DevelopDataRightSection.jsx`,
    );
    expect(right).toMatch(/savedViewsShown\s*\?/);
    expect(right).toMatch(/\.\.\.\(addRowsDoor/);
    const sheet = read("src/sections/develop/AddRowDrawer/AddRowDrawer.jsx");
    expect(sheet).toMatch(/addRowsTiles\(/);
  });

  it("the estimate method text matches dev (one try per row, no endpoint caps)", async () => {
    const { estimateHelpOf } = await import(
      "src/sections/develop-detail/Experiment/costEstimateModel"
    );
    // With experimentsBasic OFF the text stays the dev-honoured copy.
    setLaunchOverrideForTest(LAUNCH);
    const text = estimateHelpOf({ promptConfig: [] }).join("\n");
    expect(text).toMatch(/each run tries every row once/);
    expect(text).not.toMatch(/A2A|MCP|cost cap|Trials/);
    // With it ON the run settings ship shown and the text names each run's tries.
    setLaunchOverrideForTest(BASIC);
    expect(estimateHelpOf({ promptConfig: [] }).join("\n")).toMatch(
      /Tries = rows/,
    );
  });
});

// The same surfaces when showUnreleased is turned on: every surface shows,
// and a part this release does not build says so in the words its source gives.
describe("gates in shown surfaces with showUnreleased on (unreleased parts shown)", () => {
  beforeEach(() => {
    unreleased.shown = true;
  });
  afterEach(() => {
    unreleased.shown = false;
  });

  it("Run on these rows shows its rows door with experimentsBasic ON", async () => {
    const { default: RunOnRowsButton } = await import(
      "src/sections/common/RunSources/RunOnRowsButton"
    );
    const { QueryClient, QueryClientProvider } = await import(
      "@tanstack/react-query"
    );
    setLaunchOverrideForTest(SHIPPED_BASIC);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RunOnRowsButton
          datasetId="d1"
          rowIds={["r1", "r2"]}
          label="Re-test these rows"
          variant="toastAction"
        />
      </QueryClientProvider>,
    );
    // Running on picked rows is claimed in madeReal.js (exp.new.scope).
    expect(
      screen.getByRole("button", { name: "Re-test these rows" }),
    ).toBeVisible();
  });

  it("New experiment shows the kinds menu toggle next to it", async () => {
    const { default: NewExperimentButton } = await import(
      "src/sections/develop-detail/Experiment/NewExperimentButton"
    );
    setLaunchOverrideForTest(SHIPPED);
    const { QueryClient, QueryClientProvider } = await import(
      "@tanstack/react-query"
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <NewExperimentButton />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeVisible();
    // The kinds menu is claimed in madeReal.js (exp.new.kindMenu).
    expect(screen.getByTestId("new-experiment-kinds")).toBeVisible();
    client.clear();
  });

  it("the reads table shows what each evaluation reads on the sample row", async () => {
    const { default: ReadsOnSampleTable } = await import(
      "src/sections/develop-detail/Experiment/StepperComponentExperiment/ReadsOnSampleTable"
    );
    const { QueryClient, QueryClientProvider } = await import(
      "@tanstack/react-query"
    );
    // One evaluation with no template picked yet: its saved-input read stays
    // off, so the table draws with no request.
    const Harness = () => {
      const { control } = useForm({
        defaultValues: {
          promptConfig: [],
          userEvalMetrics: [{ id: "e1", name: "Tone check" }],
          experimentType: "llm",
        },
      });
      return (
        <ReadsOnSampleTable
          control={control}
          sampleRow={{ row_id: "r1" }}
          datasetId="d1"
        />
      );
    };
    setLaunchOverrideForTest(SHIPPED_BASIC);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <Harness />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("reads-on-sample")).toBeVisible();
    expect(screen.getByText("What each run and eval reads")).toBeVisible();
    expect(screen.getByTestId("reads-eval")).toHaveTextContent("Tone check");
  });

  // The machines route is served and scoped to the workspace: the shipped
  // switch offers it without the walked runners.connect claim.
  it("the connected machines query is offered while unreleased parts are shown", async () => {
    const { useMachines } = await import(
      "src/sections/common/Connect/useConnect"
    );
    setLaunchOverrideForTest(SHIPPED);
    renderHook(() => useMachines({ enabled: true }));
    expect(machinesCalls.at(-1)).toMatchObject({ enabled: true });
  });

  it("Decision tree, Remote scorer, Agreement and the jury controls show", async () => {
    const { typedTabsOf, hasTypedDetail } = await import(
      "src/sections/evals/types/typedViews"
    );
    const { default: AgreementTab } = await import(
      "src/sections/evals/alignment/AgreementTab"
    );
    const { default: CompositeChildControls } = await import(
      "src/sections/evals/types/CompositeChildControls"
    );
    const types = [
      { value: "dag", label: "Decision tree" },
      { value: "remote", label: "Remote scorer" },
    ];
    setLaunchOverrideForTest(SHIPPED);
    expect(typedTabsOf(types).map((t) => t.value)).toEqual(["dag", "remote"]);
    expect(hasTypedDetail("dag")).toBe(true);
    expect(hasTypedDetail("remote")).toBe(true);
    expect(AgreementTab.ready).toBe(true);
    render(
      <CompositeChildControls
        child={{ child_id: "c1", kind: "eval", seat: 1 }}
        rows={[]}
        onChildrenChange={() => {}}
      />,
    );
    expect(screen.getByTestId("composite-child-controls")).toBeVisible();
    expect(screen.getByRole("button", { name: "Add judge" })).toBeVisible();
  });

  it("a link with add=production opens the production sheet", async () => {
    const { addParamAction } = await import(
      "src/sections/develop-detail/DataTab/dataAccessGate"
    );
    setLaunchOverrideForTest(SHIPPED);
    expect(
      addParamAction({
        addParam: "production",
        datasetId: "d1",
        can: { edit: true },
      }),
    ).toEqual({
      kind: "open",
      request: {
        source: { kind: "sessions" },
        target: { dataset_id: "d1" },
      },
    });
  });

  it("the palette keeps every verb, link and recent", async () => {
    const { registeredCommands, launchCommandShown } = await import(
      "src/sections/common/CommandPalette/commandRegistry"
    );
    setLaunchOverrideForTest(SHIPPED);
    const sources = {
      header: [
        {
          id: "dataset.newExperiment",
          label: "Run an experiment on this dataset",
        },
        { id: "dataset.auditLog", label: "Open the dataset's audit log" },
        { id: "dataset.copyId", label: "Copy dataset id" },
        { id: "dataset.share", label: "Share" },
      ],
      runs: [
        {
          id: "run.r1",
          label: "#1A",
          href: "/dashboard/develop/experiment/e1/data",
        },
        {
          id: "go.leaderboards",
          label: "Go to Leaderboards",
          href: "/dashboard/develop/leaderboards",
        },
        {
          id: "x.addProd",
          label: "Add",
          href: "/dashboard/develop/d1?tab=data&add=production",
        },
      ],
    };
    expect(registeredCommands(sources).map((c) => c.id)).toEqual([
      "dataset.newExperiment",
      "dataset.auditLog",
      "dataset.copyId",
      "dataset.share",
      "run.r1",
      "go.leaderboards",
      "x.addProd",
    ]);
    expect(launchCommandShown({ id: "help.glossary" })).toBe(true);
    expect(launchCommandShown({ id: "help.shortcuts" })).toBe(true);
  });

  it("shortcuts: the sheet and the key handler keep Version history and Save a version", async () => {
    const { actionForEvent, shortcutRows } = await import("src/utils/keymap");
    setLaunchOverrideForTest(SHIPPED);
    expect(actionForEvent({ key: "h" }, "grid")).toBe("history");
    expect(actionForEvent({ key: "f" }, "grid")).toBe("filter");
    expect(shortcutRows("grid").map((r) => r.action)).toContain("history");
    expect(shortcutRows("row").map((r) => r.action)).toContain("saveVersion");
  });

  it("the source catalog distinguishes a closed SDK door from kinds awaiting server availability", async () => {
    const catalog = await import("src/sections/common/RunSources/catalog");
    setLaunchOverrideForTest(SHIPPED_BASIC);
    // The Voice agent is offered with Already running; it waits for the
    // server's yes (runSourceAvailability.js SERVER_YES_KINDS).
    expect(catalog.cardsForKind("rows").map((c) => c.id)).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
    ]);
    // Your code (SDK / CLI) follows them: it is not a run source, it opens a
    // panel.
    const { cards } = catalog.stepCardsFor("rows");
    const held = cards.filter((c) => c.held);
    expect(held.map((c) => c.title)).toEqual(["Your code (SDK / CLI)"]);
    // Your code opens its runner panel (the futureagi-py command is not on
    // PyPI), so it is not greyed.
    expect(catalog.cardUnavailableReason(held[0])).toBeNull();
    const voice = cards.find((c) => c.id === "voice");
    expect(voice.held).toBeFalsy();
    expect(catalog.cardUnavailableReason(voice)).toBe(
      "Not available in this deployment",
    );
    const harness = cards.find((c) => c.id === "harness");
    expect(harness.held).toBeFalsy();
    expect(catalog.cardUnavailableReason(harness)).toBeNull();
    expect(catalog.cardUnavailableReason(harness)).not.toBe(
      "Not available in this release",
    );
    held.forEach((c) =>
      expect(catalog.cardUnavailableReason(c), c.title).toBeNull(),
    );
  });

  it("the cell menu has comment, assign and split items", async () => {
    const { buildCellContextMenu } = await import(
      "src/sections/develop-detail/DataTab/DataGrid/gridContextMenu"
    );
    const noop = () => {};
    const handlers = {
      filterTo: noop,
      exclude: noop,
      showAllIn: noop,
      openRow: noop,
      copyValue: noop,
      copyRowLink: noop,
      addToQueue: noop,
      toggleSplit: noop,
      manageSplits: noop,
      commentOnRow: noop,
      assignRow: noop,
      translateCell: noop,
    };
    const params = {
      value: "hello there",
      node: { data: { row_id: "r1", row_meta: {} } },
      column: {
        getColId: () => "c1",
        getColDef: () => ({ col: { id: "c1" }, dataType: "text" }),
      },
    };
    setLaunchOverrideForTest(SHIPPED);
    const shipped = buildCellContextMenu(params, {
      splits: [{ id: "s1", name: "hard" }],
      handlers,
    })
      .filter((i) => i !== "separator")
      .map((i) => i.name);
    ["Comment on row", "Assign row to…", "Assign split"].forEach((n) =>
      expect(shipped, n).toContain(n),
    );
    expect(shipped).toContain("Open row");
    expect(shipped).toContain("Copy row link");
  });

  it("the grid footer points at experiments", async () => {
    const { dataHelpText, dataFooterParts } = await import(
      "src/sections/develop-detail/DataTab/DataGrid/dataHelp"
    );
    setLaunchOverrideForTest(SHIPPED);
    const args = { kind: "rows", total: 3, columns: [] };
    expect(dataHelpText(args).lead).toBe(
      "3 rows. Mark an input and an expected column to run experiments.",
    );
    expect(dataFooterParts(args).each).toBe(
      "mark an input and an expected column to run experiments",
    );
  });

  it("the estimate method text names each run's tries and a cost cap", async () => {
    const { estimateHelpOf } = await import(
      "src/sections/develop-detail/Experiment/costEstimateModel"
    );
    setLaunchOverrideForTest(SHIPPED_BASIC);
    const lines = estimateHelpOf({ promptConfig: [] });
    expect(lines[0]).toBe(
      "Tries = rows × each run's tries (its own Tries, else Trials).",
    );
    expect(lines).toContain(
      "A source you host bills you for its own calls. Its cost cap counts judge spend: the run stops once the next try's judges would pass the cap, so only the tries under it run and are judged.",
    );
  });
});
