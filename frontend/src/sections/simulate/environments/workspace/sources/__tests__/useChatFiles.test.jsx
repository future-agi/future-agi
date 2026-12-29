import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/simulate-environments/sources", () => ({
  useEnvironmentSources: () => ({ data: { sources: [] } }),
  usePrepareUploadSource: () => ({ mutateAsync: vi.fn() }),
  useSourceCapabilities: () => ({ data: { upload: { max_files: 5 } } }),
}));

vi.mock("../useSourceParams", () => ({
  default: () => ({
    openSource: vi.fn(),
    showSources: vi.fn(),
  }),
}));

vi.mock("../AttachmentsCard", () => ({
  default: () => null,
  ProposalsOutcome: () => null,
}));

vi.mock("../ProposalsDrawer", () => ({
  Proposals: () => null,
}));

import useChatFiles from "../useChatFiles";

describe("useChatFiles (OME-2019)", () => {
  it("imports cleanly without relying on removed reviewView exports and forwards chat turns", () => {
    const chat = {
      turns: [{ id: "t1", role: "user", text: "Hello" }],
      send: vi.fn(),
    };

    const { result } = renderHook(() =>
      useChatFiles({ id: "env-1", versioning: { enabled: true } }, chat),
    );

    expect(result.current.turns).toEqual(chat.turns);
    result.current.send("Check file");
    expect(chat.send).toHaveBeenCalledWith("Check file");
  });
});
