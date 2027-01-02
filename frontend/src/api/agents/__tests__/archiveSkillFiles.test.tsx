import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useArchiveSkillFiles } from "../archiveSkillFiles";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    agentDefinitions: {
      codeFile: (id: string, v: string) =>
        `/simulate/agent-definitions/${id}/versions/${v}/code/file/`,
    },
  },
}));

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function TestWrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }
  return TestWrapper;
};

describe("useArchiveSkillFiles", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("loads text files with relative paths and records binary/too_large skips", async () => {
    vi.mocked(axios.get).mockImplementation((_url, config) => {
      const path = (config as { params?: { path?: string } })?.params?.path;
      if (path === "skills/refund/SKILL.md") {
        return Promise.resolve({
          data: {
            path,
            kind: "text",
            content: "---\nname: refund\n---\n# Refund",
          },
        });
      }
      if (path === "skills/refund/notes.md") {
        return Promise.resolve({
          data: {
            path,
            kind: "text",
            content: "Notes body",
          },
        });
      }
      return Promise.resolve({
        data: { path, kind: "binary" },
      });
    });

    const { result } = renderHook(
      () =>
        useArchiveSkillFiles("a1", "v1", "skills/refund", [
          {
            sourcePath: "skills/refund/SKILL.md",
            relativePath: "refund/SKILL.md",
          },
          {
            sourcePath: "skills/refund/notes.md",
            relativePath: "refund/notes.md",
          },
          {
            sourcePath: "skills/refund/img.bin",
            relativePath: "refund/img.bin",
          },
        ]),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.files).toHaveLength(2);
    expect(
      result.current.data?.files.map(
        (f) => (f as File & { path?: string }).path,
      ),
    ).toEqual(["refund/SKILL.md", "refund/notes.md"]);
    expect(result.current.data?.skipped).toEqual([
      {
        path: "skills/refund/img.bin",
        reason: "Binary files can't be imported as skills.",
      },
    ]);
  });

  it("errors when SKILL.md cannot be loaded from the archive", async () => {
    vi.mocked(axios.get).mockRejectedValue({ response: { status: 404 } });

    const { result } = renderHook(
      () =>
        useArchiveSkillFiles("a1", "v1", "skills/refund", [
          {
            sourcePath: "skills/refund/SKILL.md",
            relativePath: "refund/SKILL.md",
          },
        ]),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toMatch(/SKILL\.md/);
  });
});
