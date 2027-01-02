import { beforeEach, describe, expect, it, vi } from "vitest";

const postMock = vi.hoisted(() => vi.fn());
const getMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: getMock,
      post: postMock,
    },
  };
});

import { getRlAccess, mintRlTrainerKey } from "../rlAccess";

describe("rlAccess API client", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
  });

  it("mints an rl_trainer key using simulation_environment_id (never environment_id)", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        result: {
          api_key: "fi_api_123",
          secret_key: "fi_sec_456",
          key_name: "rl-trainer-env1",
        },
      },
    });

    const key = await mintRlTrainerKey({
      keyName: "rl-trainer-env1",
      environmentId: "11111111-2222-3333-4444-555555555555",
    });

    expect(postMock).toHaveBeenCalledTimes(1);
    const [url, payload] = postMock.mock.calls[0];
    expect(url).toBe("/accounts/key/generate_secret_key/");
    expect(payload).toEqual({
      key_name: "rl-trainer-env1",
      type: "rl_trainer",
      simulation_environment_id: "11111111-2222-3333-4444-555555555555",
    });
    expect(payload).not.toHaveProperty("environment_id");
    expect(key).toEqual({
      api_key: "fi_api_123",
      secret_key: "fi_sec_456",
      key_name: "rl-trainer-env1",
      type: "rl_trainer",
    });
  });

  it("mints a workspace key without binding it to the environment", async () => {
    postMock.mockResolvedValueOnce({ data: { result: {} } });

    await mintRlTrainerKey({
      keyName: "rl-trainer-workspace",
      environmentId: "11111111-2222-3333-4444-555555555555",
      scope: "workspace",
    });

    expect(postMock.mock.calls[0][1]).toEqual({
      key_name: "rl-trainer-workspace",
      type: "rl_trainer",
    });
  });

  it("fetches RL access metadata via the contracted rl-access route", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        environment_id: "11111111-2222-3333-4444-555555555555",
        locked: true,
        rl_available: true,
        reason: null,
        lock: null,
        sessions: [],
      },
    });

    const { signal } = new AbortController();
    const resp = await getRlAccess("11111111-2222-3333-4444-555555555555", {
      signal,
    });
    expect(getMock).toHaveBeenCalledWith(
      "/simulate/api/rl-access/11111111-2222-3333-4444-555555555555/",
      { signal },
    );
    expect(resp.locked).toBe(true);
  });
});
