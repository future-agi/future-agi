import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import React from "react";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

vi.mock("../PublicLinkSection", () => ({
  default: () => <div data-testid="public-link-section-stub" />,
}));
vi.mock("src/components/custom-dialog/closable-dialog", () => ({
  default: ({ open, children }) => (open ? <div>{children}</div> : null),
}));

import ShareDatasetDialog from "../ShareDatasetDialog";

const DATASET = "0f6c9b8e-6a0e-4b8f-9d6c-2d3c1b0a9e11";

const renderDialog = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ShareDatasetDialog
        open
        onClose={() => {}}
        datasetId={DATASET}
        name="Support tickets"
      />
    </QueryClientProvider>,
  );

afterEach(() => setLaunchOverrideForTest(null));

describe("Share dialog public link section", () => {
  it("stays off in a launch build until dataset links are served", () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: ["dataset.share"],
      showUnreleased: false,
    });
    renderDialog();
    expect(screen.queryByTestId("public-link-section-stub")).toBeNull();
  });

  it("shows once the public link surface is claimed", () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: ["dataset.share", "dataset.share.publicLink"],
      showUnreleased: false,
    });
    renderDialog();
    expect(screen.getByTestId("public-link-section-stub")).toBeTruthy();
  });
});
