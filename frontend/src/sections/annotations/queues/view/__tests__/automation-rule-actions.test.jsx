import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import RuleDestinationFields, {
  destinationFromRule,
  destinationPayload,
  destinationReady,
} from "../rule-destination-fields";

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
  useGetDatasetColumns: () => ({ data: [] }),
}));

const webhook = {
  destination: "webhook",
  sampling_rate: 100,
  webhook_url: "https://hooks.example.com/x",
  webhook_secret: "",
  action_config: { include_io: false, rate_limit_per_hour: 100 },
};

describe("webhook and add-tags rule actions", () => {
  it("offers webhook and add-tags actions for traces", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={{ destination: "queue", sampling_rate: 100 }}
        onChange={onChange}
        sourceType="trace"
      />,
    );
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
    fireEvent.click(screen.getByRole("option", { name: "Webhook" }));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ destination: "webhook" }),
    );
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
    fireEvent.click(screen.getByRole("option", { name: "Add tags to traces" }));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ destination: "add_tags" }),
    );
  });

  it("disables add-tags for spans and both actions for non-trace sources", () => {
    const { unmount } = render(
      <RuleDestinationFields
        value={{ destination: "queue", sampling_rate: 100 }}
        onChange={vi.fn()}
        sourceType="observation_span"
      />,
    );
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
    expect(
      screen.getByRole("option", { name: "Add tags to traces" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("option", { name: "Webhook" })).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
    unmount();
    render(
      <RuleDestinationFields
        value={{ destination: "queue", sampling_rate: 100 }}
        onChange={vi.fn()}
        sourceType="dataset_row"
      />,
    );
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
    expect(screen.getByRole("option", { name: "Webhook" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("edits webhook URL, secret, I/O opt-in and rate cap", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={webhook}
        onChange={onChange}
        sourceType="trace"
      />,
    );
    fireEvent.change(screen.getByLabelText(/Webhook URL/), {
      target: { value: "https://other.example.com/hook" },
    });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        webhook_url: "https://other.example.com/hook",
      }),
    );
    const secret = screen.getByLabelText(/Signing secret/);
    expect(secret).toHaveAttribute("type", "password");
    fireEvent.change(secret, { target: { value: "abcdefghijklmnop" } });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ webhook_secret: "abcdefghijklmnop" }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", { name: /Include span input and output/ }),
    );
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        action_config: expect.objectContaining({ include_io: true }),
      }),
    );
    fireEvent.change(
      screen.getByRole("spinbutton", { name: "Max deliveries per hour" }),
      { target: { value: "25" } },
    );
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        action_config: expect.objectContaining({ rate_limit_per_hour: 25 }),
      }),
    );
  });

  it("explains that a stored secret is kept when left blank", () => {
    render(
      <RuleDestinationFields
        value={{ ...webhook, has_webhook_secret: true }}
        onChange={vi.fn()}
        sourceType="trace"
      />,
    );
    expect(
      screen.getByText(/Leave blank to keep the current secret/),
    ).toBeInTheDocument();
  });

  it("parses comma separated tags", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={{
          destination: "add_tags",
          sampling_rate: 100,
          action_config: { tags: [] },
        }}
        onChange={onChange}
        sourceType="trace"
      />,
    );
    fireEvent.change(screen.getByLabelText(/Tags to add/), {
      target: { value: "needs-review, slow ,, needs-review" },
    });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        action_config: { tags: ["needs-review", "slow"] },
      }),
    );
  });

  it("validates readiness per action", () => {
    expect(destinationReady({ ...webhook, webhook_secret: "x" }, "trace")).toBe(
      true,
    );
    expect(destinationReady(webhook, "trace")).toBe(false);
    expect(
      destinationReady({ ...webhook, has_webhook_secret: true }, "trace"),
    ).toBe(true);
    expect(
      destinationReady(
        {
          ...webhook,
          webhook_secret: "x",
          webhook_url: "http://hooks.example.com",
        },
        "trace",
      ),
    ).toBe(false);
    expect(
      destinationReady({ ...webhook, webhook_secret: "x" }, "dataset_row"),
    ).toBe(false);
    const tags = {
      destination: "add_tags",
      sampling_rate: 100,
      action_config: { tags: ["a"] },
    };
    expect(destinationReady(tags, "trace")).toBe(true);
    expect(destinationReady(tags, "observation_span")).toBe(false);
    expect(
      destinationReady({ ...tags, action_config: { tags: [] } }, "trace"),
    ).toBe(false);
  });

  it("round-trips a saved rule and sends only the action's fields", () => {
    const value = destinationFromRule({
      destination: "webhook",
      sampling_rate: 50,
      webhook_url: "https://hooks.example.com/x",
      has_webhook_secret: true,
      action_config: { include_io: true, rate_limit_per_hour: 10 },
    });
    expect(value).toEqual(
      expect.objectContaining({
        destination: "webhook",
        sampling_rate: 50,
        webhook_url: "https://hooks.example.com/x",
        webhook_secret: "",
        has_webhook_secret: true,
      }),
    );
    expect(destinationPayload(value)).toEqual({
      destination: "webhook",
      sampling_rate: 50,
      webhook_url: "https://hooks.example.com/x",
      action_config: { include_io: true, rate_limit_per_hour: 10 },
    });
    expect(
      destinationPayload({ ...value, webhook_secret: "new-secret" }),
    ).toEqual(expect.objectContaining({ webhook_secret: "new-secret" }));
    expect(
      destinationPayload({
        destination: "add_tags",
        sampling_rate: 100,
        action_config: { tags: ["a"] },
        dataset: "stale",
        webhook_url: "stale",
      }),
    ).toEqual({
      destination: "add_tags",
      sampling_rate: 100,
      action_config: { tags: ["a"] },
    });
  });
});
