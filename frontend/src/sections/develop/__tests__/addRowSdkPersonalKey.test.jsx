/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AddRowSDKModal from "src/sections/develop/AddRowDrawer/AddSDKModal";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: new Proxy({}, { get: () => new Proxy({}, { get: () => "/x" }) }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/content-skeleton", () => ({ default: () => null }));
vi.mock("@monaco-editor/react", () => ({
  Editor: ({ value }) => <pre data-testid="editor">{value}</pre>,
}));
// Stands in for the dialog: the key pair it hands over once it is created.
vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: ({ open, onCreated }) =>
    open ? (
      <button
        type="button"
        onClick={() =>
          onCreated({ apiKey: "pk-live-123", secretKey: "sk-live-456" })
        }
      >
        Finish key
      </button>
    ) : null,
}));

describe("Add rows via SDK", () => {
  it("fills the snippet with the key created next to it", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          dataset: { id: "d1", name: "Refunds" },
          code: {
            python_add_row:
              'os.environ["FI_API_KEY"] = "YOUR_API_KEY"\n' +
              'os.environ["FI_SECRET_KEY"] = "YOUR_SECRET_KEY"',
          },
        },
      },
    });
    render(
      <AddRowSDKModal
        open
        onClose={vi.fn()}
        datasetId="d1"
        closeDrawer={vi.fn()}
      />,
    );

    const code = async () => (await screen.findByTestId("editor")).textContent;
    expect(await code()).toContain('"YOUR_API_KEY"');

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    // By text: the open modal hides everything outside it from role queries.
    fireEvent.click(screen.getByText("Finish key"));
    expect(await code()).toContain('os.environ["FI_API_KEY"] = "pk-live-123"');
    expect(await code()).toContain(
      'os.environ["FI_SECRET_KEY"] = "sk-live-456"',
    );

    fireEvent.click(screen.getByRole("button", { name: "Forget key" }));
    expect(await code()).toContain('"YOUR_API_KEY"');
    expect(await code()).not.toContain("live");
  });
});
