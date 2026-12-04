import React, { Suspense, lazy } from "react";
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ committed: vi.fn() }));
vi.mock("../posthog", () => ({ notifyRouteCommitted: mocks.committed }));

import ReplayResumeOnCommit from "../ReplayResumeOnCommit";

describe("ReplayResumeOnCommit", () => {
  it("reports a page only once it has rendered, not while it is loading", async () => {
    let load;
    const Page = lazy(
      () =>
        new Promise((resolve) => {
          load = () => resolve({ default: () => <p>Allowed page</p> });
        }),
    );

    render(
      <MemoryRouter initialEntries={["/dashboard/home"]}>
        <Suspense fallback={<p>Loading</p>}>
          <ReplayResumeOnCommit />
          <Page />
        </Suspense>
      </MemoryRouter>,
    );

    expect(screen.getByText("Loading")).toBeInTheDocument();
    expect(mocks.committed).not.toHaveBeenCalled();

    await act(async () => load());

    expect(await screen.findByText("Allowed page")).toBeInTheDocument();
    expect(mocks.committed).toHaveBeenCalledTimes(1);
  });
});
