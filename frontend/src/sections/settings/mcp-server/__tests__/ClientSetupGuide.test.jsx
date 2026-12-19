import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { copyToClipboard } from "src/utils/copyToClipboard";
import ClientSetupGuide from "../ClientSetupGuide";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(),
}));

describe("ClientSetupGuide", () => {
  beforeEach(() => {
    enqueueSnackbar.mockReset();
    copyToClipboard.mockReset();
    copyToClipboard.mockResolvedValue(true);
  });

  it("renders the shared CodeBlock for every IDE tab including Codex follow-up command", () => {
    const { container } = render(
      <ClientSetupGuide config={{ mcp_url: "https://mcp.example.test/mcp" }} />,
    );

    const tabs = [
      { label: "Cursor", expectedBlocks: 1, snippet: '"mcpServers"' },
      { label: "Claude Code", expectedBlocks: 1, snippet: "claude mcp add" },
      {
        label: "Codex",
        expectedBlocks: 2,
        snippet: "codex mcp login futureagi",
      },
      { label: "VS Code", expectedBlocks: 1, snippet: '"mcp.servers"' },
      { label: "Claude Desktop", expectedBlocks: 1, snippet: '"mcpServers"' },
      { label: "Windsurf", expectedBlocks: 1, snippet: '"serverUrl"' },
    ];

    tabs.forEach(({ label, expectedBlocks, snippet }) => {
      fireEvent.click(screen.getByRole("tab", { name: label }));
      const blocks = container.querySelectorAll("[data-code-layout]");
      expect(blocks.length).toBe(expectedBlocks);
      const text = Array.from(blocks)
        .map((el) => el.textContent)
        .join("\n");
      expect(text).toContain(snippet);
    });
  });

  it("copies code through the shared CodeBlock control and shows a confirmation snackbar", async () => {
    render(
      <ClientSetupGuide config={{ mcp_url: "https://mcp.example.test/mcp" }} />,
    );

    const copyBtn = screen.getByRole("button", { name: "Copy code" });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(copyToClipboard).toHaveBeenCalledWith(
        expect.stringContaining("https://mcp.example.test/mcp"),
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith("Copied to clipboard", {
        variant: "success",
      });
    });
  });
});
