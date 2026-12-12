// DECISIONS-1122 D3: every Omega page frame shows its back path as a single
// grey 13px "← <Parent>" link above the title, with no icon.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  ShellTestProviders,
  ensureWebStorage,
} from "./__tests__/test-providers";
import OmegaPageFrame from "./OmegaPageFrame";
import DeploymentsFrame from "../deployments/components/DeploymentsFrame";
import SandboxPageFrame from "../sandboxes/components/SandboxPageFrame";
import HubFrame from "../hub/components/HubFrame";

const FRAMES = [
  ["OmegaPageFrame", OmegaPageFrame],
  ["DeploymentsFrame", DeploymentsFrame],
  ["SandboxPageFrame", SandboxPageFrame],
  ["HubFrame", HubFrame],
];

describe.each(FRAMES)("%s back link", (_name, Frame) => {
  it("is a grey 13px arrow link above the title, with no icon", () => {
    ensureWebStorage();
    render(
      <ShellTestProviders>
        <MemoryRouter>
          <Frame title="Detail" back={{ href: "/parent", label: "Parent" }}>
            <div />
          </Frame>
        </MemoryRouter>
      </ShellTestProviders>,
    );
    const back = screen.getByRole("link", { name: /Parent/ });
    expect(back).toHaveAttribute("href", "/parent");
    expect(back).toHaveTextContent(/^←\s*Parent$/);
    expect(back).toHaveStyle({ fontSize: "13px", fontWeight: "400" });
    expect(back.querySelector("svg")).toBeNull();
    const title = screen.getByRole("heading", { level: 1, name: "Detail" });
    expect(
      back.compareDocumentPosition(title) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});
