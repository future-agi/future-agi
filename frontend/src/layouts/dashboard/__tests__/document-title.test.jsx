// The tab title follows the page on every route change: a page with no title
// of its own never keeps the one of the page the person left.
import React from "react";
import { cleanup, render, screen, fireEvent } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { waitFor } from "@testing-library/react";
import { HelmetProvider, Helmet } from "react-helmet-async";
import { MemoryRouter, Route, Routes, Link } from "react-router-dom";
import DefaultDocumentTitle from "../DefaultDocumentTitle";

afterEach(() => {
  cleanup();
  document.title = "";
});

function Frame() {
  return (
    <HelmetProvider>
      <MemoryRouter initialEntries={["/titled"]}>
        <DefaultDocumentTitle />
        <Link to="/untitled">to untitled</Link>
        <Link to="/titled">to titled</Link>
        <Routes>
          <Route
            path="/titled"
            element={
              <Helmet>
                <title>Datasets</title>
              </Helmet>
            }
          />
          <Route path="/untitled" element={<p>no title here</p>} />
        </Routes>
      </MemoryRouter>
    </HelmetProvider>
  );
}

describe("the tab title on a route change", () => {
  it("names the page it is on, and falls back to the product name on a page with no title", async () => {
    render(<Frame />);
    await waitFor(() => expect(document.title).toBe("Datasets"));
    fireEvent.click(screen.getByText("to untitled"));
    await waitFor(() => expect(document.title).toBe("Future AGI"));
    fireEvent.click(screen.getByText("to titled"));
    await waitFor(() => expect(document.title).toBe("Datasets"));
  });
});
