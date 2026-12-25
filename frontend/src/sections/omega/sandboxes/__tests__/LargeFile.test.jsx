import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import FileViewer from "../detail/FileViewer";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const MIB = 1024 * 1024;
async function open(file, size) {
  const sandbox = sandboxView();
  renderSandboxes(
    <FileViewer
      sandbox={sandbox}
      sandboxId={sandbox.id}
      path="big.log"
      size={size}
      canEdit
      canDownload
    />,
    {
      api: fakeApi({
        readFile: vi.fn(async () => ({
          path: "big.log",
          modifiedAt: "2026-12-25T10:00:00.000Z",
          ...file,
        })),
      }),
    },
  );
  return screen.findByTestId("file-viewer");
}

describe("A file that is too large to be read whole", () => {
  it("shows its own size, how much of it is shown, and why it can't be edited", async () => {
    const viewer = await open(
      { encoding: "utf8", content: "line", bytes: MIB, truncated: true },
      11.4 * MIB,
    );
    expect(await screen.findByTestId("file-content")).toBeInTheDocument();
    expect(viewer).toHaveTextContent(/11\.4 MiB · modified/);
    expect(viewer).toHaveTextContent("showing the first 1 MiB");
    expect(screen.getByTestId("file-edit")).toBeDisabled();
    expect(screen.getByTestId("file-too-large")).toHaveTextContent(
      "Too large to edit here. Download it, or change it with a command.",
    );
  });

  it("says the size of a binary one, too", async () => {
    const viewer = await open(
      { encoding: "base64", content: "AAAA", bytes: MIB, truncated: true },
      2.9 * MIB,
    );
    expect(await screen.findByText(/Binary file \(2\.9 MiB\)/)).toBeVisible();
    expect(viewer).not.toHaveTextContent("Binary file (1 MiB)");
    expect(viewer).not.toHaveTextContent("showing the first");
  });

  it("changes nothing for a file that is shown whole", async () => {
    const viewer = await open(
      { encoding: "utf8", content: "line", bytes: MIB, truncated: false },
      MIB,
    );
    await screen.findByTestId("file-content");
    expect(viewer).toHaveTextContent(/1 MiB · modified/);
    expect(viewer).not.toHaveTextContent("showing the first");
    expect(screen.getByTestId("file-edit")).toBeEnabled();
    expect(screen.queryByTestId("file-too-large")).toBeNull();
  });
});
