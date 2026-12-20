import { getContractedApiMethods } from "src/api/contracts/api-surface";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { isPrototypeMode } from "src/utils/prototype";

const stagedWritesWorld = () =>
  isPrototypeMode() || import.meta.env?.MODE === "test";

export const isDevelopEndpointOffered = (endpointFn) =>
  stagedWritesWorld() || typeof endpointFn === "function";

/** The route Save version posts a change-set to (useSaveDatasetVersion). */
export const DATASET_VERSION_SAVE_PATH =
  "/model-hub/datasets/{dataset_id}/versions/";

/**
 * Versioned grid writes (pending changes, then Save version) are opt-in on
 * the real backend. While this is off, every cell and media edit is written
 * at once through `update_cell_value/`. Turning it on is not enough by
 * itself: the served contract must also accept Save version (POST on
 * DATASET_VERSION_SAVE_PATH), or a staged edit, and a file staged as a
 * `data:` URL, could never be saved.
 */
export const VERSIONED_GRID_WRITES = false;

/** True when the served contract accepts Save version. */
export const versionSaveServed = (
  methods = getContractedApiMethods(DATASET_VERSION_SAVE_PATH),
) => methods.includes("post");

/**
 * Whether the dataset grid may stage edits for Save version. The prototype
 * and unit tests keep staged writes; the real backend stages only when
 * VERSIONED_GRID_WRITES is on and the contract serves the save. Pure: every
 * input can be passed in.
 */
export function versionedGridWritesOn({ stagedWorld, optIn, saveServed } = {}) {
  if (stagedWorld ?? stagedWritesWorld()) return true;
  if (!(optIn ?? VERSIONED_GRID_WRITES)) return false;
  return saveServed ?? versionSaveServed();
}

/**
 * Even when `dataset.versions` is enabled in the surface registry, the grid
 * writes cell and media edits immediately via `update_cell_value/` instead of
 * staging ops into a change-set: when this build has no dataset-versions
 * routes in `axios.js`, and on the real backend until versioned writes are
 * opted in (versionedGridWritesOn).
 */
export const usesClassicDatasetWrites = (classicFlag, axiosEndpoints) =>
  Boolean(classicFlag) ||
  !isDevelopEndpointOffered(axiosEndpoints?.develop?.versions?.list) ||
  !versionedGridWritesOn();

/**
 * v2.1 g8 (access:gates): the Data tab's controls follow the dataset's own
 * access level (useDatasetAccess), not only the workspace role. A member
 * whose access is View sees the viewer grid and a read-only toolbar; Run
 * prompt / Evaluate also need Run. While the access view loads `can` is open
 * (the server's guard still refuses), so nothing flickers off. Pure.
 */
const LEGACY_ROLE_OPEN = Object.freeze({
  view: true,
  download: true,
  edit: true,
  run: true,
  manage: true,
});

/**
 * Resolve per-dataset access for develop-detail surfaces: when this build does
 * not ship the per-dataset ACL route (`!endpoints?.develop?.datasetAccess`, as
 * on `dev` prior to `#10285`) and an unmocked `useDatasetAccess` reported
 * `unavailable: true`, fall back to open ACL gates so legacy workspace roles
 * govern access instead of locking owners/editors into Viewer mode.
 *
 * When `hasEndpoint` is true or a unit test mocks `useDatasetAccess` without
 * `unavailable: true`, `access` is returned unchanged.
 */
export function resolveDevelopDatasetAccess(access, hasEndpoint = true) {
  if (!access || hasEndpoint || !access.unavailable) return access;
  return {
    ...access,
    can: LEGACY_ROLE_OPEN,
    reason: () => null,
  };
}

export const gridViewOnly = ({ roleViewer = false, can } = {}) =>
  Boolean(roleViewer) || can?.edit === false;

export function toolbarAccessGate({ can, reason } = {}) {
  const editOff = can?.edit === false;
  const runOff = can?.run === false;
  const say = (perm, fallback) =>
    (typeof reason === "function" && reason(perm)) || fallback;
  return {
    editOff,
    runOff,
    editReason: editOff
      ? say("edit", "Your access to this dataset is View")
      : "",
    runReason: runOff
      ? say("run", "Your access to this dataset doesn't include Run")
      : "",
  };
}

/**
 * v2.1 g8 (create:from-production): what `?add=production` does on the
 * dataset page — open the production sheet on this dataset, or refuse when
 * the dataset is read-only for this person. Waits while access loads (the
 * open default would let a viewer through). Pure.
 * @returns {null|{kind: "wait"}|{kind: "refuse"}|{kind: "open", request: object}}
 */
export function addParamAction({
  addParam,
  datasetId,
  can,
  roleViewer = false,
  loading = false,
} = {}) {
  if (addParam !== "production" || !datasetId) return null;
  // L6 launch switch: production failures in is absent on dev; the link
  // does nothing in a launch build (the route guard also drops the key).
  if (!isSurfaceShown("dataset.fromProduction")) return null;
  if (loading) return { kind: "wait" };
  if (gridViewOnly({ roleViewer, can })) return { kind: "refuse" };
  return {
    kind: "open",
    request: {
      source: { kind: "sessions" },
      target: { dataset_id: datasetId },
    },
  };
}
