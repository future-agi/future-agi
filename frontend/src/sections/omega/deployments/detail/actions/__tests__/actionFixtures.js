import { detailView, revisionView } from "../../../__tests__/helpers";

/** A stopped deployment's detail: status "stopped" plus who stopped it and why. */
export function stoppedDetail(overrides = {}) {
  return detailView({
    status: "stopped",
    liveRevision: 2,
    message: "Stopped.",
    stopped: {
      at: new Date(Date.now() - 5 * 60_000).toISOString(),
      by: "Ada Admin",
      reason: "Paused for maintenance",
    },
    ...overrides,
  });
}

/**
 * A stopped deployment as EE really sends it: no "stopped" status, the status
 * stays "live" and a `stopped` record carries when, who and why.
 */
export function eeStoppedDetail(overrides = {}) {
  return detailView({
    status: "live",
    liveRevision: 3,
    stopped: {
      at: new Date(Date.now() - 5 * 60_000).toISOString(),
      by: "Ada Admin",
      reason: "Paused for maintenance",
    },
    ...overrides,
  });
}

/** An EE WorkspaceDeploymentError answer: [status, body]. */
export const eeError = (status, code, message) => [
  status,
  { error: { code, message } },
];

/** Revision views carrying EE's revision view id. */
export const revisionsWithIds = () => [
  revisionView(2, { status: "live", id: "rev_2" }),
  revisionView(1, { id: "rev_1" }),
];

export const headerOf = (init, name) => {
  const h = init?.headers;
  if (!h) return undefined;
  if (typeof h.get === "function") return h.get(name) ?? undefined;
  const key = Object.keys(h).find(
    (k) => k.toLowerCase() === name.toLowerCase(),
  );
  return key ? h[key] : undefined;
};

/**
 * Build `answer(route, init)` for helpers.realApi. `handlers` has optional
 * get, stop, resume, restart, redeploy functions `(body, init) => [status, body]`;
 * rollback answers POST .../revisions/{n}/rollback as `(body, init, { revision })`;
 * anything else answers 404 (list answers an empty list).
 */
export function actionRouter(handlers = {}) {
  return (route, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const path = route.split("?")[0];
    const m =
      /^\/workspace\/deployments(?:\/(dep-[0-9a-f]{16})(?:\/([a-z-]+)|\/revisions\/(\d+)\/(rollback))?)?$/.exec(
        path,
      );
    if (!m) return [404, { error: { code: "not_found", message: "No route" } }];
    const [, id, plain, revision, rolled] = m;
    const action = plain || rolled;
    if (!id && method === "GET") return [200, { deployments: [] }];
    if (id && !action && method === "GET" && handlers.get)
      return handlers.get(undefined, init);
    if (id && method === "POST" && handlers[action]) {
      const body = init.body ? JSON.parse(init.body) : undefined;
      return handlers[action](body, init, {
        revision: revision === undefined ? undefined : Number(revision),
      });
    }
    return [404, { error: { code: "not_found", message: "No route" } }];
  };
}
