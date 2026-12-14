import { HttpResponse, bypass, http, passthrough } from "msw";
import { HOST_API } from "src/config-global";
import { answer, envState, pick, rlMode, rlState } from "./stub";
import { LOCK_SPLIT, accessFixture } from "./fixtures/access";
import { earlierLocksFixture } from "./fixtures/support";
import { lockPreviewFixture } from "./fixtures/lockPreview";

// Stand-ins for routes the local backend predates (rl-access, the lock routes, rl_trainer
// keys, versions/ locked_versions). Bodies follow dev's backend code; localStorage.rlStub =
// "off" sends them through.

const ENV_ROUTE = `${HOST_API}/simulate/api/harness-environments/:envId`;

// The lock and its earlier ones live in rlState, seeded from the access mode ("empty"
// starts unlocked, with none) and seeded again when that mode changes. A seeded lock pins the default pair of the first
// versions body it meets, as a real lock would; with no default pair (a voice
// environment, say) there is nothing to lock, so the seeded lock is dropped.
export const lockOf = (envId, versions) => {
  const state = envState(envId);
  const mode = rlMode("access");
  if (state.seededFrom !== mode) {
    state.seededFrom = mode;
    state.earlier = pick(earlierLocksFixture, mode).map((old) => ({
      ...old,
      id: crypto.randomUUID(),
    }));
    // A lock made here later is on the current versions: not stale.
    const drift = pick(accessFixture, mode).lock;
    state.lock =
      mode === "empty"
        ? null
        : {
            ...newLock(envId, pick(LOCK_SPLIT, mode)),
            stale: drift.stale,
            changedAt: drift.changed_at,
          };
  }
  const { lock } = state;
  if (lock && versions && !lock.environmentVersionId) {
    lock.environmentVersionId = defaultOf(versions, "environment")?.id;
    lock.suiteVersionId = defaultOf(versions, "suite")?.id;
    if (!lock.environmentVersionId || !lock.suiteVersionId) state.lock = null;
  }
  return state.lock;
};

// The lock as rl-ui reads name it (rl_ui_runs.lock_ref).
export const lockRef = (lock) => ({
  id: lock.id,
  label: lock.label,
  locked_at: lock.lockedAt,
  unlocked_at: lock.unlockedAt ?? null,
});

// Every lock the environment has had, newest first, as locks/ lists them.
export const lockHistory = (envId) => {
  const lock = lockOf(envId);
  return [...(lock ? [lock] : []), ...envState(envId).earlier];
};

const newLock = (envId, split, pair = {}) => {
  const now = new Date();
  const state = envState(envId);
  return {
    id: crypto.randomUUID(),
    label: `${now.getFullYear()}.${now.getMonth() + 1}.${state.earlier.length + 1}`,
    lockedAt: now.toISOString(),
    environmentVersionId: pair.environmentVersionId,
    suiteVersionId: pair.suiteVersionId,
    ...split,
  };
};

// versions/ is real: the lock routes read it for the default pair and answer with it, as
// dev does. Its 404 (versioning off, no such environment) is passed on, never hidden.
const realVersions = async (request, envId) => {
  const response = await fetch(
    bypass(`${HOST_API}/simulate/api/harness-environments/${envId}/versions/`, {
      headers: request.headers,
    }),
  );
  return response.ok ? { body: await response.json() } : { response };
};

const defaultOf = (versions, piece) =>
  (versions?.[piece] || []).find((version) => version.is_default) || null;

const lockedRow = (lock, versions, unlockedAt = null) => {
  const environment =
    (versions.environment || []).find(
      (version) => version.id === lock.environmentVersionId,
    ) || defaultOf(versions, "environment");
  const suite =
    (versions.suite || []).find(
      (version) => version.id === lock.suiteVersionId,
    ) || defaultOf(versions, "suite");
  return {
    id: lock.id,
    label: lock.label,
    environment_version_id: environment?.id,
    environment_label: environment?.label ?? null,
    suite_version_id: suite?.id,
    suite_label: suite?.label ?? null,
    locked_at: lock.lockedAt,
    locked_by: environment?.created_by ?? null,
    unlocked_at: unlockedAt,
    unlocked_by: unlockedAt ? environment?.created_by ?? null : null,
    train: lock.train,
    test: lock.test,
    ready_release: null,
    comparable_with_ready: null,
  };
};

// Adds the stand-in's locked-version history to a versions body that predates it (the
// 20 Nov backend). A body that already has locked_versions (a current backend) is left as is.
export const withLocks = (envId, versions) => {
  if ("locked_versions" in versions) return versions;
  const lock = lockOf(envId, versions);
  const { earlier } = envState(envId);
  return {
    ...versions,
    locked_versions: [
      ...(lock ? [lockedRow(lock, versions)] : []),
      ...earlier.map((old) => lockedRow(old, versions, old.unlockedAt)),
    ],
  };
};

// rl_sessions.trainer_key_of: a key made here (bound to this environment first, then
// workspace-wide, newest of each), else the fixture's.
const trainerKeyOf = (envId, fixture) => {
  const made = rlState.keys.filter((key) => !key.envId || key.envId === envId);
  const key = made.findLast((one) => one.envId === envId) ?? made.at(-1);
  if (!key) return fixture.trainer_key;
  return {
    id: key.id,
    name: key.name,
    api_key: key.masked_api_key,
    scope: key.scope,
    created_at: key.created_at,
    expires_at: null,
  };
};

const accessBody = (envId, mode, versions) => {
  const lock = lockOf(envId, versions);
  const fixture = pick(accessFixture, mode);
  return {
    environment_id: envId,
    locked: Boolean(lock),
    lock: lock
      ? {
          ...fixture.lock,
          id: lock.id,
          label: lock.label,
          locked_at: lock.lockedAt,
          stale: Boolean(lock.stale),
          changed_at: lock.changedAt ?? null,
          train_tasks: lock.train,
          test_tasks: lock.test,
        }
      : null,
    trainer_key: trainerKeyOf(envId, fixture),
    sessions: lock ? fixture.sessions : [],
  };
};

// The real list, plus the stand-in's lock while the backend has none, so the Overview lock
// card and rl-access show one lock state. Errors (versioning off, a 404) pass through.
const versions = http.get(
  `${ENV_ROUTE}/versions/`,
  async ({ request, params }) => {
    if (rlMode("versions") === "off") return passthrough();
    const { body, response } = await realVersions(request, params.envId);
    return response ?? HttpResponse.json(withLocks(params.envId, body));
  },
);

const refusal = (status, error, message, extra = {}) =>
  HttpResponse.json({ error, message, retryable: false, ...extra }, { status });

// Versioning off (a 404) has no default pair, so not locked. Any other failed read
// neither pins nor drops the seeded lock.
const access = http.get(
  `${HOST_API}/simulate/api/rl-access/:envId/`,
  ({ request, params }) =>
    answer("access", async (mode) => {
      const read = await realVersions(request, params.envId).catch(() => ({}));
      const versions =
        read.body ?? (read.response?.status === 404 ? {} : undefined);
      return accessBody(params.envId, mode, versions);
    }),
);

// _ready_pair's refusal (locked_versions.py) when there is no default pair to lock.
const NO_PAIR = {
  code: "lock_not_ready",
  message: "This environment's versions aren't ready to lock yet.",
};

const lockPreview = http.get(
  `${ENV_ROUTE}/versions/lock-preview/`,
  ({ request, params }) =>
    answer("lockPreview", async (mode) => {
      const { body, response } = await realVersions(request, params.envId);
      if (response) return response;
      const lock = lockOf(params.envId, body);
      const environment = defaultOf(body, "environment");
      const suite = defaultOf(body, "suite");
      const preview = {
        ...pick(lockPreviewFixture, mode),
        environment_version_id: environment?.id ?? null,
        suite_version_id: suite?.id ?? null,
      };
      if (!environment || !suite) {
        return {
          ...preview,
          proved: false,
          can_lock: false,
          refusal: NO_PAIR,
          train: null,
          test: null,
          test_target: null,
        };
      }
      if (!lock) return preview;
      return {
        ...preview,
        can_lock: false,
        refusal: {
          code: "version_already_locked",
          message: `Lock ${lock.label} already covers environment ${environment?.label}, scenarios ${suite?.label}.`,
        },
      };
    }),
);

const lock = http.post(`${ENV_ROUTE}/versions/lock/`, ({ request, params }) =>
  answer("lock", async (mode) => {
    const { body, response } = await realVersions(request, params.envId);
    if (response) return response;
    const { envId } = params;
    const current = lockOf(envId, body);
    if (!defaultOf(body, "environment") || !defaultOf(body, "suite")) {
      return refusal(409, NO_PAIR.code, NO_PAIR.message);
    }
    if (current) {
      return refusal(
        409,
        "version_already_locked",
        `Lock ${current.label} already covers these versions.`,
      );
    }
    const preview = pick(lockPreviewFixture, mode);
    if (!preview.can_lock) {
      return refusal(422, preview.refusal.code, preview.refusal.message, {
        train: preview.train,
        test: preview.test,
      });
    }
    const sent = await request.json();
    envState(envId).lock = newLock(
      envId,
      { train: preview.train, test: preview.test },
      {
        environmentVersionId: sent.environment_version_id,
        suiteVersionId: sent.suite_version_id,
      },
    );
    return withLocks(envId, body);
  }),
);

// Only a lock this stub made is unlocked here; any other id goes to the backend.
const unlock = http.post(
  `${ENV_ROUTE}/versions/unlock/`,
  async ({ request, params }) => {
    const { envId } = params;
    const sent = await request.clone().json();
    if (
      rlMode("unlock") !== "off" &&
      lockOf(envId)?.id !== sent.locked_version_id
    ) {
      return passthrough();
    }
    return answer("unlock", async () => {
      const { body, response } = await realVersions(request, envId);
      if (response) return response;
      const state = envState(envId);
      state.earlier.unshift({
        ...state.lock,
        unlockedAt: new Date().toISOString(),
      });
      state.lock = null;
      return withLocks(envId, body);
    });
  },
);

// mask_key in model_hub/models/api_key.py.
const maskKey = (key) =>
  key.slice(0, 4) +
  "*".repeat(Math.min(Math.max(key.length - 8, 0), 10)) +
  key.slice(-4);

const randomKey = () => crypto.randomUUID().replaceAll("-", "");

// build_error_envelope (tfc/utils/api_errors.py) for a 400 and for the SAML 403.
const errorEnvelope = (status, type, code, message, extra = {}) =>
  HttpResponse.json(
    {
      status: false,
      type,
      code,
      detail: message,
      message,
      error: message,
      result: message,
      ...extra,
    },
    { status },
  );

const SAML_MESSAGE =
  "Sign in with your password or OAuth to manage authentication factors or connected apps";

const createKey = (sent) => {
  if (rlState.keyNames.has(sent.key_name)) {
    return errorEnvelope(
      400,
      "validation_error",
      "invalid",
      "Keys with this already name exists.",
    );
  }
  const apiKey = randomKey();
  const secretKey = randomKey();
  const keyId = crypto.randomUUID();
  rlState.keyNames.add(sent.key_name);
  rlState.keys.push({
    id: keyId,
    name: sent.key_name,
    masked_api_key: maskKey(apiKey),
    scope: sent.simulation_environment_id ? "environment" : "workspace",
    envId: sent.simulation_environment_id ?? null,
    created_at: new Date().toISOString(),
  });
  return {
    status: true,
    result: {
      key_id: keyId,
      key_name: sent.key_name,
      api_key: apiKey,
      masked_api_key: maskKey(apiKey),
      secret_key: secretKey,
      masked_secret_key: maskKey(secretKey),
      expires_at: null,
    },
  };
};

// Only an rl_trainer key is answered here; the Keys page's own keys always reach the backend.
const keyCreate = http.post(
  `${HOST_API}/accounts/key/generate_secret_key/`,
  async ({ request }) => {
    const sent = await request
      .clone()
      .json()
      .catch(() => null);
    if (sent?.type !== "rl_trainer") return passthrough();
    return answer("keyCreate", (mode) =>
      mode === "saml"
        ? errorEnvelope(
            403,
            "permission_error",
            "saml_scoped_session",
            SAML_MESSAGE,
            {
              details: { detail: [SAML_MESSAGE] },
            },
          )
        : createKey(sent),
    );
  },
);

export const standIns = [
  access,
  versions,
  lockPreview,
  lock,
  unlock,
  keyCreate,
];
