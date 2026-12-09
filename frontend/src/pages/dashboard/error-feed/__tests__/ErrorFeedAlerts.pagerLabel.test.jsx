import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ErrorFeedAlerts from "../ErrorFeedAlerts";

const RULES = [
  {
    id: "rule-1",
    name: "Critical checkout issues",
    enabled: true,
    configuration: { trigger_type: "occurrences_crossed" },
  },
];

vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () => ({ data: RULES, isLoading: false, isError: false }),
  useErrorFeedAlertOptions: () => ({
    data: { projects: [] },
    isLoading: false,
    isError: false,
  }),
  useSaveErrorFeedAlert: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteErrorFeedAlert: () => ({ mutate: vi.fn() }),
  useTestErrorFeedAlert: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({
    data: [],
    isLoading: false,
    isError: false,
  }),
  useSlackChannels: () => ({ data: { channels: [] } }),
}));

// Error feed sits under Observe; its alert-rules pager must name the
// page-size picker like the shared DataTablePagination footer does.
describe("Error feed alerts pager label", () => {
  it("shows Rows per page: beside the page-size picker", () => {
    render(<ErrorFeedAlerts />);

    expect(screen.getByText("Critical checkout issues")).toBeInTheDocument();
    expect(screen.getByText("Rows per page:")).toBeInTheDocument();
    expect(screen.getByLabelText("Rows per page")).toBeInTheDocument();
    expect(screen.queryByText(/Results per page/)).toBeNull();
  });
});
