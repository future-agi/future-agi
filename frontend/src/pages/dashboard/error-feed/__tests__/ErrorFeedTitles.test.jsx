// The Error Feed list and issue pages name the browser tab, and the name goes
// away with the page.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import DefaultDocumentTitle from "src/layouts/dashboard/DefaultDocumentTitle";
import ErrorFeed from "../ErrorFeed";
import ErrorFeedDetail from "../ErrorFeedDetail";

vi.mock("../ErrorFeedView", () => ({
  default: () => <p>issue list</p>,
}));
vi.mock("../ErrorFeedDetailView", () => ({
  default: () => <p>issue detail</p>,
}));

afterEach(() => {
  cleanup();
  document.title = "";
});

describe("the Error Feed tab title", () => {
  it.each([
    ["list", ErrorFeed, "issue list"],
    ["issue", ErrorFeedDetail, "issue detail"],
  ])("is Error Feed on the %s page", async (_name, Page, content) => {
    document.title = "Datasets";
    render(
      <HelmetProvider>
        <Page />
      </HelmetProvider>,
    );
    await waitFor(() => expect(document.title).toBe("Error Feed"));
    expect(screen.getByText(content)).toBeInTheDocument();
  });

  // The default title stays mounted beside the routes, as it does in the app.
  it.each([
    ["list", ErrorFeed, "issue list"],
    ["issue", ErrorFeedDetail, "issue detail"],
  ])(
    "goes back to the product name after leaving the %s page",
    async (_name, Page, content) => {
      render(
        <HelmetProvider>
          <MemoryRouter initialEntries={["/titled"]}>
            <DefaultDocumentTitle />
            <Link to="/untitled">to untitled</Link>
            <Routes>
              <Route path="/titled" element={<Page />} />
              <Route path="/untitled" element={<p>no title here</p>} />
            </Routes>
          </MemoryRouter>
        </HelmetProvider>,
      );
      await waitFor(() => expect(document.title).toBe("Error Feed"));

      fireEvent.click(screen.getByText("to untitled"));
      await waitFor(() => expect(document.title).toBe("Future AGI"));
      expect(screen.queryByText(content)).not.toBeInTheDocument();
    },
  );
});
