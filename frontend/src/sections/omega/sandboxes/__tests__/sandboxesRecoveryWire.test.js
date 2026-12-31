import { expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { createSandboxesApi } from "../api/sandboxesApi";

const LIST = "/omega/api/workspace/sandboxes";
const RECORD = `${LIST}/sbx_example`;
const OFF = "sandboxes_unavailable";
const STOCK = "Sandboxes are not enabled on this deployment.";
const FALLBACK = "Sandboxes aren't available right now.";
const REGION = "Sandboxes are paused for this region.";
const MASKED = "An operator needs to review the sandbox binding.";
const UPGRADE = "Sandboxes are paused during an upgrade.";
const UPGRADE_ALIAS =
  "Sandboxes are turned off on this deployment during an upgrade.";
const MAINTENANCE = "Sandboxes are paused for maintenance.";

const json = (status, body, headers = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
const codedOff = (fields = {}) => ({ code: OFF, ...fields });
const offList = (refusal = {}) => ({
  schemaVersion: "omega-workspace-sandboxes/v1",
  sandboxes: [],
  caps: {
    sizes: [],
    templates: [],
    createRefusal: { field: "deployment", code: OFF, ...refusal },
  },
});

const mint = async () => ({
  token: "omega_delegate_example.a.b",
  expiresAt: Date.now() + 45_000,
});

function setup(answer, { mintAssertion = vi.fn(mint), onError } = {}) {
  const fetchImpl = vi.fn(answer);
  const shared = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion,
    sleep: vi.fn(async () => {}),
  });
  // Optional existing error metadata seam; request handling is still the real
  // shared client. Capture identity here to check the adapter rethrows it.
  const omegaJson = onError
    ? (path, init) =>
        shared.omegaJson(path, init).catch((error) => {
          onError(error);
          throw error;
        })
    : shared.omegaJson;
  return {
    api: createSandboxesApi({ omegaJson, omegaFetch: shared.omegaFetch }),
    fetchImpl,
    mintAssertion,
  };
}

async function rejection(promise) {
  const error = await promise.catch((reason) => reason);
  expect(error).toBeInstanceOf(OmegaError);
  return error;
}

const slot = (kind, family = null) => ({ kind, family });
const canonical = (family) => slot("canonical", family);
const failure = (kind, retryAfter = null) => ({ kind, retryAfter });
const diagnostic = (redactedMessage = false, version = null) => ({
  status: 503,
  version,
  redactedMessage,
});
const facts = (operation, status, patch = {}) => ({
  operation,
  origin: "http",
  status,
  marker: null,
  reason: slot("absent"),
  message: slot("absent"),
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: null,
  settingsDenial: null,
  create: null,
  failure: null,
  ...patch,
});
const offFacts = (operation, status, patch) =>
  facts(operation, status, { marker: "deployment-off", ...patch });

const families = [
  ["upgrade", UPGRADE_ALIAS],
  ["maintenance", MAINTENANCE],
  ["plan", "Your plan includes no sandboxes."],
  [
    "artifact_store",
    "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired.",
  ],
];

it.each(
  families.flatMap(([family, reason]) =>
    [200, 409, 503].map((status) => [family, status, reason]),
  ),
)(
  "L001 preserves the %s family on %i without passing through wire prose",
  async (family, status, reason) => {
    const body =
      status === 200
        ? offList({ reason })
        : { error: { code: OFF, message: MASKED, detail: { reason } } };
    const { api, fetchImpl } = setup(async () => json(status, body));
    const expected = offFacts("list", status, {
      reason: canonical(family),
      message: slot(status === 200 ? "absent" : "masked"),
      reasonAuthority: "reason",
      reasonFamily: family,
    });
    if (status === 200) {
      expect(await api.list()).toStrictEqual({ ...body, facts: expected });
    } else {
      const error = await rejection(api.list());
      expect(error).toMatchObject({
        status,
        code: OFF,
        reason,
        message: FALLBACK,
      });
      expect(error.sandboxesFacts).toStrictEqual(expected);
    }
    expect(fetchImpl.mock.calls).toEqual([
      [LIST, expect.objectContaining({ method: "GET" })],
    ]);
  },
);

it("L012 classifies the normalized upgrade sentence from Settings caps only", async () => {
  const { schemaVersion, caps } = offList({
    reason: ` ${UPGRADE.toUpperCase()} `,
  });
  const body = {
    schemaVersion,
    caps,
    settings: {},
    operator: {},
    canEdit: false,
    message: MAINTENANCE,
  };
  const { api, fetchImpl } = setup(async () => json(200, body));
  expect(await api.settings()).toStrictEqual({
    ...body,
    facts: offFacts("settings", 200, {
      reason: canonical("upgrade"),
      reasonAuthority: "reason",
      reasonFamily: "upgrade",
    }),
  });
  expect(fetchImpl.mock.calls).toEqual([
    [`${LIST}/settings`, expect.objectContaining({ method: "GET" })],
  ]);
});

it.each([
  ["stock", STOCK, "stock", "stock-or-absent"],
  ["omitted", undefined, "absent", "stock-or-absent"],
  ["null", null, "absent", "stock-or-absent"],
  ["blank", " \t ", "blank", "stock-or-absent"],
  ["obsolete region", REGION, "nonstock", "unresolved"],
  [
    "stock prefix with extra prose",
    `${STOCK} Try again later.`,
    "nonstock",
    "unresolved",
  ],
  ["unreadable", { text: UPGRADE }, "unreadable", "unresolved"],
])(
  "BS-RESOLVER-FROZEN keeps %s caps reason evidence distinct",
  async (_name, reason, kind, authority) => {
    const body = offList({ reason });
    const { api } = setup(async () => json(200, body));
    expect((await api.list()).facts).toStrictEqual(
      offFacts("list", 200, {
        reason: slot(kind),
        reasonAuthority: authority,
      }),
    );
  },
);

it("L130 preserves a hard template marker and the legacy caps payload", async () => {
  const body = {
    ...offList(),
    caps: {
      sizes: [{ id: "small", available: true }],
      templates: [{ id: "base", available: true }],
      defaultSize: "small",
      defaultTemplate: "base",
      createRefusal: {
        field: "template",
        reason: "A required image is missing.",
      },
    },
  };
  const { api } = setup(async () => json(200, body));
  expect(await api.list()).toStrictEqual({
    ...body,
    facts: facts("list", 200, { marker: "other-create-refusal" }),
  });
});

it("L053 obtains deployment-off facts from the owning record GET", async () => {
  const { api, fetchImpl } = setup(async () =>
    json(409, codedOff({ message: STOCK })),
  );
  const error = await rejection(api.get("sbx_example"));
  expect(fetchImpl.mock.calls).toEqual([
    [RECORD, expect.objectContaining({ method: "GET" })],
  ]);
  expect(error.sandboxesFacts).toStrictEqual(
    offFacts("record", 409, {
      message: slot("stock"),
      reasonAuthority: "stock-or-absent",
    }),
  );
});

it("BS-RESOLVER-FROZEN a coded 409 with both slots absent retains only stock or absent authority", async () => {
  const { api } = setup(async () => json(409, codedOff()));
  const error = await rejection(api.list());
  expect(error.sandboxesFacts).toStrictEqual(
    offFacts("list", 409, {
      reasonAuthority: "stock-or-absent",
    }),
  );
});

it("L045 a stock 503 supplies status but no redacted message presence", async () => {
  const { api } = setup(async () => json(503, codedOff({ message: STOCK })));
  const error = await rejection(api.list());
  expect(error.sandboxesFacts).toStrictEqual(
    offFacts("list", 503, {
      message: slot("stock"),
      reasonAuthority: "stock-or-absent",
      diagnostic: diagnostic(),
    }),
  );
});

it.each([
  ["missing", undefined, null],
  ["valid", "v1.2.3", "v1.2.3"],
  ["rejected", "not/a/version", null],
])(
  "L138 scopes 503 diagnostics to Settings with %s version metadata",
  async (_name, supplied, version) => {
    const onError = vi.fn((error) => {
      if (supplied !== undefined) error.version = supplied;
    });
    const { api, fetchImpl } = setup(async () => json(503, codedOff()), {
      onError,
    });
    const error = await rejection(api.settings());
    expect(error).toBe(onError.mock.calls[0][0]);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("settings", 503, {
        reasonAuthority: "stock-or-absent",
        diagnostic: diagnostic(false, version),
      }),
    );
  },
);

it("L141 distinguishes a masked 503 message from the stock client copy", async () => {
  const { api } = setup(async () => json(503, codedOff({ message: MASKED })));
  const error = await rejection(api.list());
  expect(error.message).toBe(FALLBACK);
  expect(error.sandboxesFacts).toStrictEqual(
    offFacts("list", 503, {
      message: slot("masked"),
      reasonAuthority: "unresolved",
      diagnostic: diagnostic(true),
    }),
  );
});

it.each([
  ["omitted text", {}, "absent", "stock-or-absent", false],
  [
    "actual text matching the client fallback",
    { message: FALLBACK },
    "stock",
    "stock-or-absent",
    false,
  ],
  [
    "proxy boilerplate on a coded answer",
    { message: "Service unavailable." },
    "nonstock",
    "unresolved",
    false,
  ],
  [
    "obsolete regional wording",
    { message: REGION },
    "nonstock",
    "unresolved",
    true,
  ],
  [
    "object message",
    { message: { text: REGION } },
    "unreadable",
    "unresolved",
    false,
  ],
])(
  "L149 records the actual message slot for %s",
  async (_name, fields, kind, authority, redacted) => {
    const { api } = setup(async () => json(503, codedOff(fields)));
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("list", 503, {
        message: slot(kind),
        reasonAuthority: authority,
        diagnostic: diagnostic(redacted),
      }),
    );
  },
);

it.each([409, 503])(
  "R3-B4-CONFLICT keeps competing canonical families unconfirmed on %i",
  async (status) => {
    const { api } = setup(async () =>
      json(status, codedOff({ reason: MAINTENANCE, message: UPGRADE_ALIAS })),
    );
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("list", status, {
        reason: canonical("maintenance"),
        message: canonical("upgrade"),
        reasonAuthority: "conflict",
        diagnostic: status === 503 ? diagnostic() : null,
      }),
    );
  },
);

it.each([409, 503])(
  "R3-B4-STOCK-SUBSTANTIVE declines stock inference on %i with regional text",
  async (status) => {
    const { api } = setup(async () =>
      json(
        status,
        codedOff({ reason: "Sandboxes aren't set up.", message: REGION }),
      ),
    );
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("list", status, {
        reason: slot("stock"),
        message: slot("nonstock"),
        reasonAuthority: "unresolved",
        diagnostic: status === 503 ? diagnostic(true) : null,
      }),
    );
  },
);

const precedenceCases = [
  ["message with absent reason", {}, slot("absent"), "message"],
  ["message with blank reason", { reason: "  " }, slot("blank"), "message"],
  [
    "message with stock reason",
    { reason: "Sandboxes aren't set up." },
    slot("stock"),
    "message",
  ],
  [
    "message behind a substantive reason",
    { reason: REGION },
    slot("nonstock"),
    "unresolved",
  ],
  [
    "message behind a nested reason object",
    {
      error: { reason: { family: "upgrade" }, detail: { reason: MAINTENANCE } },
    },
    slot("unreadable"),
    "unresolved",
  ],
];
it.each(
  [409, 503].flatMap((status) =>
    precedenceCases.map(([name, ...rest]) => [status, name, ...rest]),
  ),
)(
  "R3-B4-MESSAGE-FALLBACK classifies %i %s",
  async (status, _name, slots, reason, authority) => {
    const { api } = setup(async () =>
      json(
        status,
        codedOff({ ...slots, message: ` ${UPGRADE_ALIAS.toUpperCase()} ` }),
      ),
    );
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("list", status, {
        reason,
        message: canonical("upgrade"),
        reasonAuthority: authority,
        reasonFamily: authority === "message" ? "upgrade" : null,
        diagnostic:
          status === 503 && authority === "unresolved" ? diagnostic() : null,
      }),
    );
  },
);

it.each([409, 503])(
  "R3-B4-MESSAGE-FALLBACK prefers a canonical reason to regional prose on %i",
  async (status) => {
    const { api } = setup(async () =>
      json(status, codedOff({ reason: UPGRADE, message: REGION })),
    );
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toStrictEqual(
      offFacts("list", status, {
        reason: canonical("upgrade"),
        message: slot("nonstock"),
        reasonAuthority: "reason",
        reasonFamily: "upgrade",
      }),
    );
  },
);

const readOwners = [
  ["list", (api) => api.list(), LIST],
  ["settings", (api) => api.settings(), `${LIST}/settings`],
  ["record", (api) => api.get("sbx_example"), RECORD],
];
it.each(readOwners)(
  "R3-GAP-S1-WIRE-CONFLICT preserves conflict versus stock control on the %s GET",
  async (operation, read, path) => {
    const { api, fetchImpl } = setup(
      vi
        .fn()
        .mockImplementationOnce(async () =>
          json(409, codedOff({ reason: UPGRADE, message: MAINTENANCE })),
        )
        .mockImplementationOnce(async () =>
          json(409, codedOff({ reason: STOCK, message: REGION })),
        )
        .mockImplementationOnce(async () =>
          json(409, codedOff({ reason: UPGRADE, message: STOCK })),
        ),
    );
    const conflict = await rejection(read(api));
    const unresolved = await rejection(read(api));
    const resolved = await rejection(read(api));
    expect(
      fetchImpl.mock.calls.map(([url, init]) => [url, init.method]),
    ).toStrictEqual(Array.from({ length: 3 }, () => [path, "GET"]));
    expect(conflict.sandboxesFacts).toStrictEqual(
      offFacts(operation, 409, {
        reason: canonical("upgrade"),
        message: canonical("maintenance"),
        reasonAuthority: "conflict",
      }),
    );
    expect(unresolved.sandboxesFacts).toStrictEqual(
      offFacts(operation, 409, {
        reason: slot("stock"),
        message: slot("nonstock"),
        reasonAuthority: "unresolved",
      }),
    );
    expect(resolved.sandboxesFacts).toStrictEqual(
      offFacts(operation, 409, {
        reason: canonical("upgrade"),
        message: slot("stock"),
        reasonAuthority: "reason",
        reasonFamily: "upgrade",
      }),
    );
  },
);

it("L144 distinguishes an answered replacement 503 from the previous stock 200", async () => {
  const { api, fetchImpl } = setup(
    vi
      .fn()
      .mockImplementationOnce(async () => json(200, offList({ reason: STOCK })))
      .mockImplementationOnce(async () => json(503, codedOff())),
  );
  const previous = await api.list();
  const replacement = await rejection(api.list());
  expect(fetchImpl).toHaveBeenCalledTimes(2);
  expect(previous.facts).toStrictEqual(
    offFacts("list", 200, {
      reason: slot("stock"),
      reasonAuthority: "stock-or-absent",
    }),
  );
  expect(replacement.sandboxesFacts).toStrictEqual(
    offFacts("list", 503, {
      reasonAuthority: "stock-or-absent",
      diagnostic: diagnostic(),
    }),
  );
});

it("L147 a failed replacement send supplies no answer or diagnostics", async () => {
  const { api, fetchImpl } = setup(
    vi
      .fn()
      .mockImplementationOnce(async () =>
        json(503, codedOff({ message: REGION })),
      )
      .mockRejectedValueOnce(new TypeError("Synthetic connection failure")),
  );
  const previous = await rejection(api.list());
  const replacement = await rejection(api.list());
  expect(
    fetchImpl.mock.calls.filter(([url]) => url !== "/omega/api/healthz"),
  ).toHaveLength(2);
  for (const [url, init] of fetchImpl.mock.calls) {
    if (url === "/omega/api/healthz") expect(init?.redirect).toBe("manual");
  }
  expect(replacement.sandboxesFacts).toStrictEqual(
    facts("list", null, {
      origin: "transport",
      failure: failure("network"),
    }),
  );
  expect(previous.sandboxesFacts).toStrictEqual(
    offFacts("list", 503, {
      message: slot("nonstock"),
      reasonAuthority: "unresolved",
      diagnostic: diagnostic(true),
    }),
  );
});

const mintError = (code, status, state = "unavailable", extra = {}) =>
  new OmegaError({ state, status, code, ...extra });

it.each([
  ["signed-out", mintError("session_ended", 401, "signed-out"), null],
  [
    "reauth-required",
    mintError("omega_reauthentication_required", 401, "reauth"),
    null,
  ],
  ["session-unavailable", mintError("session_exchange_unavailable", 503), null],
  ["network", mintError("session_exchange_unavailable", null), null],
  [
    "session-invalid",
    mintError("invalid_session_exchange_response", null),
    null,
  ],
  [
    "session-throttled",
    mintError("session_exchange_throttled", 429, "error", { retryAfter: 4 }),
    4,
  ],
])(
  "L026 normalizes pre-read %s without a Sandboxes answer",
  async (kind, mintFailure, retryAfter) => {
    const { api, fetchImpl } = setup(vi.fn(), {
      mintAssertion: vi.fn().mockRejectedValue(mintFailure),
    });
    const error = await rejection(api.settings());
    expect(
      fetchImpl.mock.calls.filter(([url]) => url !== "/omega/api/healthz"),
    ).toEqual([]);
    for (const [, init] of fetchImpl.mock.calls) {
      expect(init?.redirect).toBe("manual");
    }
    expect(error).toMatchObject({
      status: mintFailure.status,
      code: mintFailure.code,
    });
    expect(error.sandboxesFacts).toStrictEqual(
      facts("settings", null, {
        origin: "session",
        failure: failure(kind, retryAfter),
      }),
    );
  },
);

it.each([
  [504, "http-504", "omega_remote_timeout"],
  [502, "timeout", "omega_remote_timeout"],
  [401, "sign-in-unconfirmed", "unauthorized"],
])(
  "L026 an answered %i is a %s failure, not a deployment marker",
  async (status, kind, code) => {
    const { api } = setup(async () => json(status, { code }));
    const error = await rejection(api.list());
    expect(error.sandboxesFacts).toMatchObject(
      facts("list", status, { failure: failure(kind) }),
    );
  },
);

it("BS-RESOLVER-FROZEN discards an earlier real 503 when the next key needs a recent sign-in check", async () => {
  const { api, fetchImpl } = setup(
    async () =>
      json(
        503,
        { code: "verification_unavailable", message: UPGRADE_ALIAS },
        { "retry-after": "0" },
      ),
    {
      mintAssertion: vi
        .fn()
        .mockImplementationOnce(mint)
        .mockRejectedValueOnce(
          mintError("omega_reauthentication_required", 401, "reauth"),
        ),
    },
  );
  const error = await rejection(api.list());
  expect(fetchImpl).toHaveBeenCalledTimes(1);
  expect(error.sandboxesFacts).toStrictEqual(
    facts("list", null, {
      origin: "session",
      failure: failure("reauth-required"),
    }),
  );
});

it("BS-RESOLVER-FROZEN discards an earlier real 503 when remint fails with the same status", async () => {
  const mintAssertion = vi
    .fn()
    .mockImplementationOnce(mint)
    .mockRejectedValueOnce(mintError("session_exchange_unavailable", 503));
  const { api, fetchImpl } = setup(
    async () =>
      json(
        503,
        {
          code: "verification_unavailable",
          message: UPGRADE_ALIAS,
        },
        { "retry-after": "0" },
      ),
    { mintAssertion },
  );
  const error = await rejection(api.list());
  expect(mintAssertion).toHaveBeenCalledTimes(2);
  expect(fetchImpl).toHaveBeenCalledTimes(1);
  expect(error).toMatchObject({
    status: 503,
    code: "session_exchange_unavailable",
  });
  expect(error.sandboxesFacts).toStrictEqual(
    facts("list", null, {
      origin: "session",
      failure: failure("session-unavailable"),
    }),
  );
});

it("BS-RESOLVER-FROZEN uses the final sent 503 when the same-status retry does answer", async () => {
  const { api, fetchImpl, mintAssertion } = setup(
    vi
      .fn()
      .mockImplementationOnce(async () =>
        json(
          503,
          { code: "verification_unavailable", message: UPGRADE_ALIAS },
          { "retry-after": "0" },
        ),
      )
      .mockImplementationOnce(async () =>
        json(503, codedOff({ message: REGION })),
      ),
  );
  const error = await rejection(api.list());
  expect(mintAssertion).toHaveBeenCalledTimes(2);
  expect(fetchImpl).toHaveBeenCalledTimes(2);
  expect(error.sandboxesFacts).toStrictEqual(
    offFacts("list", 503, {
      message: slot("nonstock"),
      reasonAuthority: "unresolved",
      diagnostic: diagnostic(true),
    }),
  );
});

it("BS-RESOLVER-FROZEN an unreadable 503 body does not prove typed off or absent slots", async () => {
  const { api } = setup(async () => json(503, "Service unavailable."));
  const error = await rejection(api.list());
  expect(error.sandboxesFacts).toStrictEqual(
    facts("list", 503, {
      reason: slot("unreadable"),
      message: slot("unreadable"),
      failure: failure("other"),
    }),
  );
});

const privateBody = {
  error: {
    code: "role_forbidden",
    detail: { reason: "not_creator", verb: "view" },
  },
};
it.each([
  ["answered 404", 404, { code: "not_found" }, "not-found"],
  ["route missing", 403, { code: "route_not_in_manifest" }, "not-found"],
  ["path refused", 403, { code: "path_refused" }, "not-found"],
  ["creator-only view", 403, privateBody, "private"],
  [
    "creator-only mutation",
    403,
    {
      error: {
        code: "role_forbidden",
        detail: { reason: "not_creator", verb: "pause" },
      },
    },
    null,
  ],
  ["generic denial", 403, { code: "forbidden" }, null],
])(
  "S6-RECORD-OUTCOMES classifies %s on the actual record route",
  async (_name, status, body, terminal) => {
    const { api, fetchImpl } = setup(async () => json(status, body));
    const error = await rejection(api.get("sbx_example"));
    expect(fetchImpl.mock.calls).toEqual([
      [RECORD, expect.objectContaining({ method: "GET" })],
    ]);
    expect(error.sandboxesFacts).toMatchObject({
      operation: "record",
      origin: "http",
      status,
      marker: null,
      record: terminal,
      settingsDenial: null,
      diagnostic: null,
      failure: terminal ? null : failure("other"),
    });
  },
);

it("S6-RECORD-OUTCOMES a pre-read 403 cannot retire the record as private", async () => {
  const { api, fetchImpl } = setup(vi.fn(), {
    mintAssertion: vi.fn().mockRejectedValue(
      mintError("session_exchange_refused", 403, "refused", {
        reason: "not_creator",
        detail: { verb: "view" },
      }),
    ),
  });
  const error = await rejection(api.get("sbx_example"));
  expect(fetchImpl).not.toHaveBeenCalled();
  expect(error.sandboxesFacts).toStrictEqual(
    facts("record", null, {
      origin: "session",
      failure: failure("session-refused"),
    }),
  );
});

it("L026 only an answered role denial can be a possible Settings join denial", async () => {
  const { api } = setup(async () =>
    json(403, {
      error: { code: "role_forbidden", detail: { role: "member" } },
    }),
  );
  const error = await rejection(api.settings());
  expect(error.sandboxesFacts).toStrictEqual(
    facts("settings", 403, {
      settingsDenial: "possible-role-denial",
      failure: failure("other"),
    }),
  );
});

it.each([
  [
    "canonical reason",
    409,
    codedOff({ reason: UPGRADE }),
    "full-scope",
    "reason",
    "upgrade",
  ],
  [
    "canonical message",
    503,
    codedOff({ message: UPGRADE_ALIAS }),
    "full-scope",
    "message",
    "upgrade",
  ],
  [
    "bare service error",
    503,
    { message: "Service unavailable." },
    "bare-503",
    null,
    null,
  ],
  [
    "typed 503 without a cause",
    503,
    codedOff(),
    "bare-503",
    "stock-or-absent",
    null,
  ],
  [
    "typed 409 with a stock reason",
    409,
    codedOff({ reason: STOCK }),
    "local",
    "stock-or-absent",
    null,
  ],
  [
    "typed 409 with conflicting reasons",
    409,
    codedOff({ reason: UPGRADE, message: MAINTENANCE }),
    "local",
    "conflict",
    null,
  ],
  [
    "network-on-only failure",
    503,
    { code: "egress_firewall_missing", message: UPGRADE },
    "network-on-only",
    null,
    null,
  ],
  [
    "selected template refusal",
    409,
    {
      code: "template_unavailable",
      detail: { field: "template", reason: UPGRADE },
    },
    "local",
    null,
    null,
  ],
])(
  "BS-POST-DRAWER keeps %s in its proven POST scope",
  async (_name, status, body, create, authority, family) => {
    const { api, fetchImpl } = setup(async () => json(status, body));
    const input = { templateId: "base", network: "none" };
    const error = await rejection(
      api.create(input, { idempotencyKey: "create-example" }),
    );
    expect(fetchImpl.mock.calls).toEqual([
      [
        LIST,
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify(input),
          headers: expect.objectContaining({
            "Idempotency-Key": "create-example",
          }),
        }),
      ],
    ]);
    expect(error.sandboxesFacts).toMatchObject({
      operation: "create",
      origin: "http",
      status,
      create,
      reasonAuthority: authority,
      reasonFamily: family,
      diagnostic: null,
    });
    if (create === "full-scope")
      expect(error.sandboxesFacts.marker).toBe("deployment-off");
  },
);

it("BS-RESOLVER-FROZEN preserves legacy record and create return shapes", async () => {
  // Shape compatibility only, not a supported deployment or admission proof.
  const sandbox = { id: "sbx_example" };
  const { api } = setup(async () => json(200, { sandbox }));
  await expect(api.get(sandbox.id)).resolves.toStrictEqual(sandbox);
  await expect(api.create({})).resolves.toStrictEqual(sandbox);
});

it("L149 preserves legacy read error fields and sandboxMessage", async () => {
  const { api } = setup(async () => json(503, codedOff({ message: MASKED })));
  await expect(api.list()).rejects.toMatchObject({
    status: 503,
    code: OFF,
    state: "unavailable",
    message: FALLBACK,
    sandboxMessage: { message: null, hasMessage: true },
  });
});
