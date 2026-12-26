/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SharedView from "../SharedView";

const mocks = vi.hoisted(() => ({
  useResolveSharedLink: vi.fn(),
}));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useParams: () => ({ token: "test-token" }),
  };
});

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("src/api/shared-links", () => ({
  useResolveSharedLink: mocks.useResolveSharedLink,
}));

describe("SharedView score distribution widget label", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
  });

  it('labels a distribution chart widget as "Distribution" to match the dashboard editor', () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "dashboard",
        resource_id: "dash-123456789012",
        data: {
          id: "dash-123456789012",
          name: "Quality Dashboard",
          widget_count: 1,
          widgets: [
            {
              id: "w-1",
              name: "Quality Score",
              width: 6,
              height: 4,
              query_config: {
                metrics: [
                  {
                    id: "m-1",
                    name: "Quality",
                    aggregation: "avg",
                  },
                ],
              },
              chart_config: { chart_type: "distribution" },
            },
          ],
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Distribution")).toBeInTheDocument();
    expect(screen.queryByText("score distribution")).not.toBeInTheDocument();
  });
});
