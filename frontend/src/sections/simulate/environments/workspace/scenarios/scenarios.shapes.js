import PropTypes from "prop-types";

// Local PropTypes shapes for the Scenarios tab. Kept in the scenarios folder
// (not workspace.shapes.js) so this Wave-2 slice owns its own contracts.

export const PERSONA_SHAPE = PropTypes.shape({
  name: PropTypes.string,
  slug: PropTypes.string,
  role: PropTypes.string,
  gender: PropTypes.string,
  ageGroup: PropTypes.string,
  traits: PropTypes.arrayOf(PropTypes.string),
});

export const SUB_TASK_SHAPE = PropTypes.oneOfType([
  PropTypes.string,
  PropTypes.shape({
    id: PropTypes.string,
    label: PropTypes.string,
    text: PropTypes.string,
    title: PropTypes.string,
  }),
]);

export const SCENARIO_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  name: PropTypes.string,
  title: PropTypes.string,
  summary: PropTypes.string,
  useCase: PropTypes.string,
  task: PropTypes.string,
  situation: PropTypes.string,
  expected: PropTypes.string,
  outcome: PropTypes.string,
  turns: PropTypes.number,
  critical: PropTypes.bool,
  persona: PERSONA_SHAPE,
  surfaceTask: PropTypes.object,
  subTasks: PropTypes.arrayOf(SUB_TASK_SHAPE),
  callActors: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      role: PropTypes.string,
      channel: PropTypes.string,
      side: PropTypes.oneOf(["caller", "world"]),
      effective_trigger: PropTypes.object,
      when_label: PropTypes.string,
      timeout_label: PropTypes.string,
      instruction: PropTypes.string,
      actions: PropTypes.arrayOf(PropTypes.object),
    }),
  ),
  doorProblem: PropTypes.shape({
    code: PropTypes.oneOf(["fault_unreachable", "actor_no_door"]),
    message: PropTypes.string,
  }),
  faults: PropTypes.arrayOf(
    PropTypes.shape({
      action: PropTypes.string,
      mode: PropTypes.string,
      on_call: PropTypes.number,
      delay_seconds: PropTypes.number,
      status: PropTypes.number,
      message: PropTypes.string,
    }),
  ),
  conversationBranch: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.arrayOf(PropTypes.string),
  ]),
  branchCategory: PropTypes.string,
  // What the unsaved changes do to the row, while the list shows them.
  draftChange: PropTypes.oneOf(["added", "changed", "unchanged"]),
  // Unified synthetic-modality materialization fields (camelCase and snake_case).
  mediaPreviewUrl: PropTypes.string,
  media_preview_url: PropTypes.string,
  mediaKind: PropTypes.string,
  media_kind: PropTypes.string,
  materializationSpec: PropTypes.object,
  materialization_spec: PropTypes.object,
  groundTruthDigest: PropTypes.string,
  ground_truth_digest: PropTypes.string,
  split: PropTypes.string,
});

export const USE_CASE_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  label: PropTypes.string,
});

export const GROUP_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  label: PropTypes.string,
  rows: PropTypes.arrayOf(SCENARIO_SHAPE),
});

export const BATCH_SHAPE = PropTypes.shape({
  version: PropTypes.shape({
    id: PropTypes.string,
    label: PropTypes.string,
    origin: PropTypes.string,
    createdAt: PropTypes.string,
    createdBy: PropTypes.string,
  }).isRequired,
  latest: PropTypes.bool,
  only: PropTypes.bool,
});

export const ENV_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  name: PropTypes.string,
  tools: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string, desc: PropTypes.string }),
  ),
  rules: PropTypes.arrayOf(PropTypes.string),
  worldSurface: PropTypes.object,
});

// Only the slice this tab reads. The full workspace env-state shape lands with
// the shared workspace.shapes.js in a later wave.
export const ENV_STATE_SHAPE = PropTypes.shape({
  scenarios: PropTypes.arrayOf(SCENARIO_SHAPE),
});
