import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render as baseRender } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ErrorBoundary } from "react-error-boundary";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { logger } from "src/utils/logger";
import { render, screen } from "src/utils/test-utils";
import RouteErrorBoundary from "..";

const Boom = ({ message = "bad row at Row.jsx:12" }) => {
  throw new Error(message);
};

beforeEach(() => {
  // React prints every caught render error itself.
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(logger, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("RouteErrorBoundary", () => {
  it("shows a page that can be retried, without the error's own text", () => {
    render(
      <RouteErrorBoundary>
        <Boom />
      </RouteErrorBoundary>,
    );

    expect(
      screen.getByText("This page couldn't be displayed"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("bad row");
  });

  it("reports the error with where it happened", () => {
    render(
      <RouteErrorBoundary>
        <Boom />
      </RouteErrorBoundary>,
    );

    expect(logger.error).toHaveBeenCalledTimes(1);
    expect(logger.error).toHaveBeenCalledWith(
      "Page render failed",
      expect.objectContaining({ message: "bad row at Row.jsx:12" }),
      { componentStack: expect.stringContaining("Boom") },
    );
  });

  it("shows the next page once the user goes there", async () => {
    const Menu = () => {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/other")}>Other page</button>;
    };
    baseRender(
      <MemoryRouter initialEntries={["/broken"]}>
        <Menu />
        <RouteErrorBoundary>
          <Routes>
            <Route path="/broken" element={<Boom />} />
            <Route path="/other" element={<p>Other page is fine</p>} />
          </Routes>
        </RouteErrorBoundary>
      </MemoryRouter>,
    );

    await userEvent.click(screen.getByRole("button", { name: "Other page" }));

    expect(screen.getByText("Other page is fine")).toBeInTheDocument();
  });

  it("leaves a chunk missing after a deploy to the app's silent reload", () => {
    render(
      <ErrorBoundary fallback={<p>App boundary</p>}>
        <RouteErrorBoundary>
          <Boom message="Failed to fetch dynamically imported module: /assets/a.js" />
        </RouteErrorBoundary>
      </ErrorBoundary>,
    );

    expect(screen.getByText("App boundary")).toBeInTheDocument();
    expect(logger.error).not.toHaveBeenCalled();
  });
});
