import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

const previewProps = vi.hoisted(() => vi.fn());

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../SmartPreview", () => ({
  default: (props) => {
    previewProps(props);
    return null;
  },
}));

const entry = {
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "llm call",
    metadata: { team: "support" },
    span_attributes: { "gen_ai.request.model": "test-model" },
  },
};

it("unit: keeps one attributes object for a span while searching", async () => {
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane entry={entry} projectId="project-1" readOnly />
    </QueryClientProvider>,
  );
  await user.type(screen.getByPlaceholderText("Search"), "model");
  await waitFor(() =>
    expect(previewProps.mock.lastCall[0].searchQuery).toBe("model"),
  );
  const seen = previewProps.mock.calls.map(([props]) => props.attributes);
  expect(seen[0]).toEqual({
    team: "support",
    "gen_ai.request.model": "test-model",
  });
  expect(new Set(seen).size).toBe(1);
});
