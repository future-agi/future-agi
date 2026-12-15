import React from "react";
import { beforeAll, describe, it, expect, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { act, render, screen } from "src/utils/test-utils";

import GatewayPageFrame from "../GatewayPageFrame";
import { GATEWAY_ADMIN_NOTICE } from "../../../constants/gatewayAdmin";

let mockOrgLevel = 3;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

// The frame loads the notice on demand; load it once so a page that shows
// nothing has rendered it, not merely not yet.
beforeAll(async () => {
  await import("../../GatewayAdminNotice");
});

const renderFrame = async (props) => {
  render(
    <HelmetProvider>
      <GatewayPageFrame
        title="Providers"
        description="Your own provider keys."
        actions={<button type="button">Add provider</button>}
        {...props}
      >
        <div data-testid="page-content">Content</div>
      </GatewayPageFrame>
    </HelmetProvider>,
  );
  await act(async () => {});
};

// A gateway config page passes adminNotice, so a Member or a Viewer reads
// why its controls are disabled right under the page's title, before the
// content.
describe("GatewayPageFrame adminNotice", () => {
  it("puts the reason under the title and description, above the content", async () => {
    mockOrgLevel = 3;
    await renderFrame({ adminNotice: true });
    const line = screen.getByText(GATEWAY_ADMIN_NOTICE);
    const heading = screen.getByRole("heading", { level: 1 });
    const description = screen.getByText("Your own provider keys.");
    const content = screen.getByTestId("page-content");
    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(follows(heading, line)).toBe(true);
    expect(follows(description, line)).toBe(true);
    expect(follows(line, content)).toBe(true);
    expect(screen.getAllByTestId("gateway-admin-notice")).toHaveLength(1);
  });

  it("shows no reason on a page that does not ask for it", async () => {
    mockOrgLevel = 3;
    await renderFrame();
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
  });

  it.each([15, 8])("shows org level %s no reason", async (level) => {
    mockOrgLevel = level;
    await renderFrame({ adminNotice: true });
    expect(screen.queryByTestId("gateway-admin-notice")).toBeNull();
  });
});
