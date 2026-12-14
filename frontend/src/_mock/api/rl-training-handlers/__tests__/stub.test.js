import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
} from "vitest";
import { setupServer } from "msw/node";
import { HOST_API } from "src/config-global";
import {
  AccountsKeyGenerateSecretKeyResponse,
  SimulateApiHarnessEnvironmentsVersionsLockPreviewResponse,
  SimulateApiHarnessEnvironmentsVersionsResponse,
} from "src/generated/api-contracts/api.zod";
import { rlMode } from "../stub";
import { standIns, withLocks } from "../standIns";
import { lockPreviewFixture } from "../fixtures/lockPreview";

const server = setupServer(...standIns);
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => localStorage.removeItem("rlStub"));
afterAll(() => server.close());

describe("rlMode", () => {
  it.each([
    [null, "access", "off"],
    ["off", "access", "off"],
    ["loading", "runs", "loading"],
    ['{"default":"empty","locks":"full"}', "locks", "full"],
    ['{"default":"empty","locks":"full"}', "runs", "empty"],
    ['{"access":"empty"}', "runs", "full"],
    ['{"access":', "access", "full"],
    ["nonsense", "access", "full"],
  ])("rlStub %s gives %s the mode %s", (stored, name, mode) => {
    if (stored !== null) localStorage.setItem("rlStub", stored);
    expect(rlMode(name)).toBe(mode);
  });
});

const createKey = (body) =>
  fetch(`${HOST_API}/accounts/key/generate_secret_key/`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

describe("stand-ins follow the generated contract", () => {
  beforeEach(() => localStorage.setItem("rlStub", "full"));

  it("answers an RL trainer key as the backend does, and refuses its name twice", async () => {
    const first = await createKey({
      key_name: "RL trainer · a",
      type: "rl_trainer",
    });
    const created = await first.json();
    expect(() =>
      AccountsKeyGenerateSecretKeyResponse.parse(created),
    ).not.toThrow();

    const again = await createKey({
      key_name: "RL trainer · a",
      type: "rl_trainer",
    });
    expect(again.status).toBe(400);
    expect(await again.json()).toMatchObject({
      code: "invalid",
      result: "Keys with this already name exists.",
    });
  });

  it("refuses a SAML-scoped session with the backend's code", async () => {
    localStorage.setItem("rlStub", '{"keyCreate":"saml"}');
    const refused = await createKey({
      key_name: "RL trainer · b",
      type: "rl_trainer",
    });
    expect(refused.status).toBe(403);
    expect(await refused.json()).toMatchObject({
      code: "saml_scoped_session",
      type: "permission_error",
    });
  });

  it.each(Object.keys(lockPreviewFixture))("lock-preview %s", (mode) => {
    const pair = {
      environment_version_id: crypto.randomUUID(),
      suite_version_id: crypto.randomUUID(),
    };
    expect(() =>
      SimulateApiHarnessEnvironmentsVersionsLockPreviewResponse.parse({
        ...lockPreviewFixture[mode],
        ...pair,
      }),
    ).not.toThrow();
  });

  it("adds the seeded lock to a versions body without locked_versions, and leaves one that has them", () => {
    const pair = {
      environment: crypto.randomUUID(),
      suite: crypto.randomUUID(),
    };
    const piece = (id) => [{ id, label: "v1", is_default: true }];
    const old = {
      agent: [],
      environment: piece(pair.environment),
      suite: piece(pair.suite),
    };
    const merged = withLocks("env-merge", old);
    // The active lock, then the two earlier ones the full mode seeds.
    expect(merged.locked_versions).toEqual([
      expect.objectContaining({
        environment_version_id: pair.environment,
        suite_version_id: pair.suite,
        unlocked_at: null,
      }),
      expect.objectContaining({ unlocked_at: expect.any(String) }),
      expect.objectContaining({ unlocked_at: expect.any(String) }),
    ]);
    expect(() =>
      SimulateApiHarnessEnvironmentsVersionsResponse.shape.locked_versions.parse(
        merged.locked_versions,
      ),
    ).not.toThrow();

    const current = { ...old, locked_versions: [] };
    expect(withLocks("env-merge", current)).toBe(current);
  });

  it("seeds no lock on an environment with no default pair", () => {
    const voice = { agent: [], environment: [], suite: [] };
    expect(
      withLocks("env-voice", voice).locked_versions.filter(
        (one) => !one.unlocked_at,
      ),
    ).toEqual([]);
  });
});
