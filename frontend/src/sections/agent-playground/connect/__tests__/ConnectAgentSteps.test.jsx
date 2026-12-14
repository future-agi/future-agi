import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { AgentDetails } from "../ConnectAgentSteps";

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({ mutate: vi.fn(), isPending: false }),
  }),
);

describe("AgentDetails", () => {
  it("labels the Name input and marks it required for assistive tech", () => {
    const { container } = render(
      <AgentDetails
        name=""
        onName={vi.fn()}
        envNames={[]}
        values={{}}
        onValue={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText("Support agent");
    expect(input).toHaveAttribute("aria-required", "true");
    const label = container.querySelector(`label[for="${input.id}"]`);
    expect(label).not.toBeNull();
    expect(label).toHaveTextContent("Name");
    expect(label.querySelector('[aria-hidden="true"]')).toHaveTextContent("*");
  });
});
