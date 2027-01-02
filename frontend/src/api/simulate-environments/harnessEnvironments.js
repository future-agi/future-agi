import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { MAX_ENV_SEARCH_LENGTH } from "./environmentListParams";
import { versionPickFields } from "./versions";

/**
 * The dedicated environments resource, mirroring `src/api/harness/harness.js`.
 * List is paginated ({ count, next, previous, total_pages, current_page,
 * results }); delete returns 204 and also cancels a live run server-side.
 *
 * Detail, rename and remove-evaluation come from the updated
 * contract. Detail and rename reuse the already-contracted
 * `/harness-environments/{id}/` path, so apiPath() accepts them today (the gate
 * validates the path template, not the method). The remove-evaluation path is
 * new: apiPath() throws `API path is not in generated contract` until the
 * backend lands the endpoint and `npm run contracts:generate` regenerates the
 * Swagger surface. That is intentional — the call is written in its final form
 * and starts working the moment the surface includes it, with no code change.
 */

const environmentsPath = () => apiPath("/simulate/api/harness-environments/");
const environmentPath = (id) =>
  apiPath("/simulate/api/harness-environments/{id}/", { id });
const environmentRunPath = (id) =>
  apiPath("/simulate/api/harness-environments/{id}/run/", { id });
const environmentRunByIdempotencyKeyPath = (id) =>
  apiPath("/simulate/api/harness-environments/{id}/runs/by-idempotency-key/", {
    id,
  });
const environmentEvaluationsPath = (id) =>
  apiPath("/simulate/api/harness-environments/{id}/evaluations/", { id });
const environmentEvaluationRequirementPath = (id, evalConfigId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evaluations/{eval_config_id}/requirement/",
    { id, eval_config_id: evalConfigId },
  );
const environmentEvaluationPath = (id, evalConfigId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evaluations/{eval_config_id}/",
    { id, eval_config_id: evalConfigId },
  );

/**
 * Every filter is optional; one left out is not sent.
 * @param {{
 *   page?: number | null,
 *   limit?: number | null,
 *   search?: string | null,
 *   status?: string | null,
 *   agentType?: string | null,
 *   agentDefinitionId?: string | null,
 * }} [filters]
 * @param {{ signal?: AbortSignal }} [options]
 */
export const listHarnessEnvironments = async (
  { page, limit, search, status, agentType, agentDefinitionId } = {},
  { signal } = {},
) => {
  const params = {};
  if (page != null) params.page = page;
  if (limit != null) params.limit = limit;
  if (search) params.search = search.slice(0, MAX_ENV_SEARCH_LENGTH);
  if (status) params.status = status;
  if (agentType) params.agent_type = agentType;
  if (agentDefinitionId) params.agent_definition_id = agentDefinitionId;
  return (await axios.get(environmentsPath(), { params, signal })).data;
};

export const deleteHarnessEnvironment = async (id) =>
  (await axios.delete(environmentPath(id))).data;

// Detail: the full environment (overview / contract / world / scenarios /
// evaluations / settings). Sections are null until the stage that produces them
// finishes, so every consumer must be null-tolerant.
export const getHarnessEnvironment = async (id, { signal } = {}) =>
  (await axios.get(environmentPath(id), { signal })).data;

// `picks` ({agent, environment, suite} → version id) carries only the pieces
// the user changed; the rest run the environment's defaults. A `split` of the
// locked version with no scenarioIds runs every scenario of that split. A
// `rerun` ({ sourceRunId, only }) marks a re-run of that run's failed or flaky
// scenarios; named scenarios still win over the server's pick.
/**
 * @param {string} id
 * @param {string[] | null | undefined} scenarioIds
 * @param {number} trials
 * @param {string} idempotencyKey
 * @param {import("./versions").VersionPicks | null} [picks]
 * @param {string | null} [seed]
 * @param {string | null} [split]
 * @param {string[] | null} [excludeIds]
 * @param {number | string | null} [maxCredits]
 * @param {{ sourceRunId: string, only: string } | null} [rerun]
 * @param {string | null} [personaId]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessRunSubmitResponseApi>}
 */
export const runHarnessEnvironment = async (
  id,
  scenarioIds,
  trials,
  idempotencyKey,
  picks,
  seed,
  split,
  excludeIds = null,
  maxCredits = null,
  rerun = null,
  personaId = null,
) =>
  (
    await axios.post(
      environmentRunPath(id),
      {
        // None for a run of them all: the server runs the whole suite (less excludeIds), or the split.
        // A failed/flaky re-run names the run and lets the server pick, since ids sent would win over its pick.
        ...(scenarioIds && !rerun ? { scenario_ids: scenarioIds } : {}),
        ...(!scenarioIds && !rerun && excludeIds?.length
          ? { exclude_scenario_ids: excludeIds }
          : {}),
        trials,
        ...(split ? { split } : {}),
        ...versionPickFields(picks),
        // Omitted so the run keeps the environment's seed.
        ...(seed != null ? { seed } : {}),
        ...(rerun
          ? { source_run_id: rerun.sourceRunId, only: rerun.only }
          : {}),
        // Omitted so the server applies the workspace policy ceiling if configured.
        ...(maxCredits != null ? { max_credits: maxCredits } : {}),
        // Omitted so each scenario uses its own default persona.
        ...(personaId ? { persona_id: personaId } : {}),
      },
      { headers: { "Idempotency-Key": idempotencyKey } },
    )
  ).data;

// §8 rename: `name` is the only editable field. The response is the full §6
// detail body with `overview.name` updated, so callers can seed the detail
// cache from it rather than refetching.
/**
 * @param {string} id
 * @param {string} key
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").RunByIdempotencyKeyResponseApi>}
 */
export const getRunByIdempotencyKey = async (id, key) =>
  (
    await axios.get(environmentRunByIdempotencyKeyPath(id), {
      params: { key },
    })
  ).data;

export const patchHarnessEnvironmentBlockerField = async (id, field, value) =>
  (await axios.patch(environmentPath(id), { [field]: value })).data;

export const renameHarnessEnvironment = async (id, name) =>
  (await axios.patch(environmentPath(id), { name })).data;

export const updateHarnessEnvironmentEgressDomains = async (
  id,
  allowedEgressDomains,
) =>
  (
    await axios.patch(environmentPath(id), {
      allowed_egress_domains: allowedEgressDomains,
    })
  ).data;

// Remove an applied evaluation (soft delete). Returns 204; the caller must
// re-fetch the detail and read `evaluations.selected` rather than removing
// locally.
export const deleteAppliedEvaluation = async (id, evalConfigId) =>
  (await axios.delete(environmentEvaluationPath(id, evalConfigId))).data;

export const addSuggestedEvaluation = async (
  id,
  { name, required, passThreshold },
) =>
  (
    await axios.post(environmentEvaluationsPath(id), {
      name,
      required,
      pass_threshold: passThreshold,
    })
  ).data;

export const setEvaluationRequirement = async (
  id,
  evalConfigId,
  { required, passThreshold },
) =>
  (
    await axios.patch(environmentEvaluationRequirementPath(id, evalConfigId), {
      required,
      pass_threshold: passThreshold,
    })
  ).data;

// Edit an applied evaluation. Same path as the remove; the body carries only
// the fields being changed and never grades. The 200 body is the updated eval
// in the run test's `simulate_eval_configs_detail` item shape.
export const updateAppliedEvaluation = async (id, evalConfigId, body) =>
  (await axios.patch(environmentEvaluationPath(id, evalConfigId), body)).data;

// Turn the tool-call judge on or off. PUT with the whole state of the switch;
// the 200 body is the full detail (`settings.enable_tool_evaluation`), so the
// caller seeds the detail cache from it. 409 turning it on for a voice
// environment whose agent has no version yet.
export const setToolCallEvaluation = async (id, enabled) =>
  (
    await axios.put(
      apiPath(
        "/simulate/api/harness-environments/{id}/evaluations/tool-call/",
        { id },
      ),
      { enable_tool_evaluation: enabled },
    )
  ).data;

const runEvaluationsPath = (id, executionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/runs/{execution_id}/evaluations/",
    { id, execution_id: executionId },
  );

// Add one evaluation from inside a run. Same body as the environment-level
// add (`{ name }`), and does what it does first (same refusals, same
// idempotency) before queuing grading for the run's finished calls. The 202
// body is the five counts —
// { queued, skipped_existing, skipped_in_flight, skipped_pending,
// completed_calls } — not the environment detail, so there is nothing in
// this response to seed the applied list from.
export const addRunEvaluation = async (id, executionId, name) =>
  (await axios.post(runEvaluationsPath(id, executionId), { name })).data;

const runEvaluationsAgainPath = (id, executionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/runs/{execution_id}/evaluations/run/",
    { id, execution_id: executionId },
  );

// Grade a finished run's calls again with evals the environment already has,
// without rerunning the calls. The 202 body is `{ call_execution_count }`.
// A refusal carries its sentence under `detail`; a 503 means the grading job
// could not be queued and every score is as it was.
export const runEvaluationsAgain = async (
  id,
  executionId,
  evalConfigIds,
  options,
) =>
  (
    await axios.post(runEvaluationsAgainPath(id, executionId), {
      eval_config_ids: evalConfigIds,
      ...(options?.enableToolEvaluation !== undefined && {
        enable_tool_evaluation: options.enableToolEvaluation,
      }),
    })
  ).data;

export const updateHarnessEnvironmentSurfaceSites = async (id, body) =>
  (await axios.patch(`${environmentPath(id)}surface-sites/`, body)).data;
