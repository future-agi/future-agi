import { describe, it, expect, vi, beforeEach } from "vitest";

const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    falconAI: {
      connector: (id) => `/falcon-ai/mcp-connectors/${id}/`,
      connectorAuth: (id) => `/falcon-ai/mcp-connectors/${id}/authenticate/`,
    },
  },
}));

import { authenticateConnector } from "../useFalconAPI";

describe("authenticateConnector", () => {
  beforeEach(() => {
    mockPost.mockReset();
  });

  it("sends withCredentials so the browser receives the OAuth binding cookie across origins", async () => {
    mockPost.mockResolvedValue({
      data: {
        status: true,
        auth_type: "oauth",
        authorization_url: "https://auth.example.com/authorize?state=abc",
      },
    });

    const result = await authenticateConnector("conn-123");

    expect(mockPost).toHaveBeenCalledWith(
      "/falcon-ai/mcp-connectors/conn-123/authenticate/",
      undefined,
      { withCredentials: true },
    );
    expect(result.authorization_url).toBe(
      "https://auth.example.com/authorize?state=abc",
    );
  });
});
