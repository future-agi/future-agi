import React from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import SandboxSdkModal from "../components/SandboxSdkModal";
import { CAPS_V2, renderSandboxes } from "./helpers";

const withClipboard = (value) =>
  Object.defineProperty(navigator, "clipboard", { value, configurable: true });
const before = navigator.clipboard;
afterEach(() => {
  withClipboard(before);
  delete document.execCommand;
});
const clickCopy = async () => {
  renderSandboxes(
    <SandboxSdkModal open onClose={vi.fn()} caps={CAPS_V2} canCreate />,
  );
  const button = screen.getByTestId("sdk-copy-code");
  await act(async () => fireEvent.click(button));
  return button;
};

describe("Copy in the API quickstart", () => {
  it("says Copied only after the text was copied", async () => {
    const writeText = vi.fn(async () => {});
    withClipboard({ writeText });
    expect(await clickCopy()).toHaveTextContent("Copied!");
    expect(writeText.mock.calls[0][0]).toContain("curl");
  });

  it("says so when the browser blocks it", async () => {
    withClipboard({
      writeText: vi.fn(async () => {
        throw new Error("blocked");
      }),
    });
    expect(await clickCopy()).toHaveTextContent("Copy snippet");
    expect(await screen.findByText(/Couldn't copy/)).toBeInTheDocument();
  });

  it("copies another way on a page without a clipboard", async () => {
    withClipboard(undefined);
    let taken = "";
    document.execCommand = vi.fn(() => {
      taken = document.activeElement.value;
      return true;
    });
    expect(await clickCopy()).toHaveTextContent("Copied!");
    expect(taken).toContain("curl");
  });
});
