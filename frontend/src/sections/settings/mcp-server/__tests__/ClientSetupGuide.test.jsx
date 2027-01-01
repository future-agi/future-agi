import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { copyToClipboard } from "src/utils/copyToClipboard";
import ClientSetupGuide from "../ClientSetupGuide";
import { buildMcpClientConfigs } from "../clientSetupSnippets";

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
      { label: "VS Code", expectedBlocks: 1, snippet: '"servers"' },
      {
        label: "Claude Desktop",
        expectedBlocks: 1,
        snippet: "https://mcp.example.test/mcp",
      },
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

  it("uses .vscode/mcp.json for VS Code and Settings > Connectors URL for Claude Desktop", () => {
    const mcpUrl = "https://mcp.example.test/mcp";
    render(<ClientSetupGuide config={{ mcp_url: mcpUrl }} />);

    fireEvent.click(screen.getByRole("tab", { name: "VS Code" }));
    expect(screen.getByText(".vscode/mcp.json")).toBeInTheDocument();
    expect(screen.queryByText(".vscode/settings.json")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "Claude Desktop" }));
    expect(screen.getByText("MCP server URL")).toBeInTheDocument();
    expect(screen.getByText(/Settings > Connectors/)).toBeInTheDocument();
    expect(
      screen.queryByText("claude_desktop_config.json"),
    ).not.toBeInTheDocument();

    const configs = buildMcpClientConfigs(mcpUrl);
    expect(JSON.parse(configs.vscode)).toEqual({
      servers: { futureagi: { type: "http", url: mcpUrl } },
    });
    expect(configs.claudeDesktop).toBe(mcpUrl);
  });

  it("copies code through the shared CodeBlock control and shows a confirmation snackbar", async () => {
    render(
      <ClientSetupGuide config={{ mcp_url: "https://mcp.example.test/mcp" }} />,
    );

    const copyBtn = screen.getByRole("button", { name: "Copy" });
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

  it("copies MCP URL via copyToClipboard and reports failure", async () => {
    const mcpUrl = "http://192.0.2.10:8000/mcp";
    render(<ClientSetupGuide config={{ mcp_url: mcpUrl }} />);

    fireEvent.click(screen.getByRole("button", { name: "Copy URL" }));
    await waitFor(() => {
      expect(copyToClipboard).toHaveBeenCalledWith(mcpUrl);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "MCP URL copied to clipboard",
        { variant: "success" },
      );
    });

    enqueueSnackbar.mockReset();
    copyToClipboard.mockResolvedValueOnce(false);
    fireEvent.click(screen.getByRole("button", { name: "Copy URL" }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringMatching(/could not copy/i),
        { variant: "error" },
      );
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "MCP URL copied to clipboard",
      expect.anything(),
    );
  });

  it("copies Claude Code command via copyToClipboard", async () => {
    const mcpUrl = "http://192.0.2.10:8000/mcp";
    render(<ClientSetupGuide config={{ mcp_url: mcpUrl }} />);

    fireEvent.click(screen.getByRole("tab", { name: "Claude Code" }));
    fireEvent.click(screen.getByRole("button", { name: "Copy command" }));

    await waitFor(() => {
      expect(copyToClipboard).toHaveBeenCalledWith(
        expect.stringContaining(mcpUrl),
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Claude Code command copied — paste it in your terminal",
        { variant: "success" },
      );
    });

    enqueueSnackbar.mockReset();
    copyToClipboard.mockResolvedValueOnce(false);
    fireEvent.click(screen.getByRole("button", { name: "Copy command" }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringMatching(/could not copy/i),
        { variant: "error" },
      );
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Claude Code command copied — paste it in your terminal",
      expect.anything(),
    );
  });
});
