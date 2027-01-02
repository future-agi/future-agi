import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { EMPTY_ENV_FILTERS } from "src/api/simulate-environments/environmentListParams";
import { NOT_PROVIDED } from "../myEnvironments.constants";

const agentReads = vi.hoisted(() => []);
const agentRead = vi.hoisted(() => ({ current: null }));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: (...args) => {
    agentReads.push(args);
    return (
      agentRead.current || {
        data: {
          items: [
            { id: "a1", name: "Billing" },
            { id: "a2", name: "Returns" },
          ],
          total: 2,
        },
      }
    );
  },
}));

const { default: EnvironmentFilters } = await import(
  "../components/EnvironmentFilters"
);

const COUNTS = { building: 1, running: 0, completed: 30, failed: 6 };

const renderBar = ({
  value = EMPTY_ENV_FILTERS,
  statusCounts = COUNTS,
} = {}) => {
  const onChange = vi.fn();
  render(
    <EnvironmentFilters
      value={value}
      onChange={onChange}
      statusCounts={statusCounts}
    />,
  );
  return onChange;
};

const openMenu = (name) =>
  fireEvent.mouseDown(screen.getByRole("combobox", { name }));
const option = (name) =>
  within(screen.getByRole("listbox")).getByRole("option", {
    name: new RegExp(`^${name}`),
  });

describe("EnvironmentFilters", () => {
  it("shows search, status, agent type and agent, none disabled", () => {
    renderBar();
    const search = screen.getByPlaceholderText(
      "Search by environment or agent name, repository or exact ID",
    );
    expect(search).not.toBeDisabled();
    for (const name of ["Status", "Agent type", "Agent"]) {
      expect(screen.getByRole("combobox", { name })).not.toHaveAttribute(
        "aria-disabled",
        "true",
      );
    }
    expect(screen.getByRole("combobox", { name: "Status" })).toHaveTextContent(
      "All statuses",
    );
    expect(
      screen.getByRole("combobox", { name: "Agent type" }),
    ).toHaveTextContent("All agent types");
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "All agents",
    );
  });

  it("lists the statuses with their counts and a total", () => {
    renderBar();
    openMenu("Status");
    expect(option("All statuses")).toHaveTextContent("37");
    expect(option("Ready")).toHaveTextContent("30");
    for (const label of ["Building", "Failed"])
      expect(option(label)).toBeInTheDocument();
    expect(
      within(screen.getByRole("listbox")).queryByRole("option", {
        name: /^Running/,
      }),
    ).toBeNull();
  });

  it("lists every status without counts when the API sends none", () => {
    renderBar({ statusCounts: NOT_PROVIDED });
    openMenu("Status");
    for (const label of [
      "Reading the agent",
      "Reading sources",
      "Applying changes",
      "Source failed",
      "Needs review",
      "Needs input",
      "Awaiting approval",
      "Building",
      "Running",
      "Ready",
      "Failed",
    ])
      expect(option(label)).toHaveTextContent(new RegExp(`^${label}$`));
  });

  it("shows source statuses with their counts and filters by the chosen source status", () => {
    const onChange = renderBar({
      statusCounts: {
        reading: 1,
        reading_sources: 2,
        applying_sources: 1,
        source_failed: 3,
        needs_review: 4,
        needs_input: 0,
        awaiting_approval: 1,
        building: 0,
        running: 0,
        completed: 5,
        failed: 0,
      },
    });
    openMenu("Status");
    expect(option("All statuses")).toHaveTextContent("17");
    expect(option("Reading sources")).toHaveTextContent("2");
    expect(option("Applying changes")).toHaveTextContent("1");
    expect(option("Source failed")).toHaveTextContent("3");
    expect(option("Needs review")).toHaveTextContent("4");
    fireEvent.click(option("Applying changes"));
    expect(onChange).toHaveBeenCalledWith({
      ...EMPTY_ENV_FILTERS,
      status: "applying_sources",
    });
  });

  it("sends Ready as the completed status", () => {
    const onChange = renderBar();
    openMenu("Status");
    fireEvent.click(option("Ready"));
    expect(onChange).toHaveBeenCalledWith({
      ...EMPTY_ENV_FILTERS,
      status: "completed",
    });
  });

  it("picks one agent type", () => {
    const onChange = renderBar();
    openMenu("Agent type");
    fireEvent.click(option("Voice"));
    expect(onChange).toHaveBeenCalledWith({
      ...EMPTY_ENV_FILTERS,
      agentType: "voice",
    });
  });

  it("caps the menu height so a long agent list scrolls", () => {
    renderBar();
    openMenu("Agent");
    const paper = screen.getByRole("listbox").closest(".MuiPaper-root");
    expect(getComputedStyle(paper).maxHeight).toBe("320px");
  });

  it("picks one agent by id", () => {
    const onChange = renderBar();
    openMenu("Agent");
    fireEvent.click(option("Billing"));
    expect(onChange).toHaveBeenCalledWith({
      ...EMPTY_ENV_FILTERS,
      agentId: "a1",
    });
  });

  it("offers Clear only while something is set", () => {
    renderBar();
    expect(screen.queryByRole("button", { name: /^Clear/ })).toBeNull();
  });

  it("clears every filter at once", () => {
    const onChange = renderBar({
      value: { ...EMPTY_ENV_FILTERS, agentId: "a1", status: "failed" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Clear/ }));
    expect(onChange).toHaveBeenCalledWith(EMPTY_ENV_FILTERS);
  });

  it("names an agent from the URL that isn't in the menu, instead of All agents", () => {
    renderBar({ value: { ...EMPTY_ENV_FILTERS, agentId: "gone" } });
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "Selected agent",
    );
  });

  it("asks for the agent names only once the Agent menu opens", () => {
    agentReads.length = 0;
    renderBar();
    const [params, options] = agentReads.at(-1);
    expect(params).toEqual({ page: 0, pageSize: 100, optionsOnly: true });
    expect(options).toEqual({ enabled: false, staleTime: 5 * 60 * 1000 });

    openMenu("Agent");
    expect(agentReads.at(-1)[1].enabled).toBe(true);
  });

  it("asks for the agent names at once for an agent from the URL", () => {
    agentReads.length = 0;
    renderBar({ value: { ...EMPTY_ENV_FILTERS, agentId: "a2" } });
    expect(agentReads.at(-1)[1].enabled).toBe(true);
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "Returns",
    );
  });

  describe("while the agent names are missing", () => {
    afterEach(() => {
      agentRead.current = null;
    });

    it("says the agents are loading", () => {
      agentRead.current = { isLoading: true, isError: false };
      renderBar();
      openMenu("Agent");
      expect(option("Loading agents")).toHaveAttribute("aria-disabled", "true");
    });

    it("says the agents couldn't load and asks again when reopened", () => {
      const refetch = vi.fn();
      agentRead.current = { isLoading: false, isError: true, refetch };
      renderBar();
      openMenu("Agent");
      expect(option("Couldn't load agents")).toHaveAttribute(
        "aria-disabled",
        "true",
      );
      expect(refetch).toHaveBeenCalledTimes(1);
    });

    it("shows neither line once the agents are there", () => {
      renderBar();
      openMenu("Agent");
      expect(
        within(screen.getByRole("listbox"))
          .getAllByRole("option")
          .map((item) => item.textContent),
      ).toEqual(["All agents", "Billing", "Returns"]);
    });
  });

  it("doesn't offer Clear for a search of only spaces", () => {
    renderBar({ value: { ...EMPTY_ENV_FILTERS, search: "   " } });
    expect(screen.queryByRole("button", { name: /^Clear/ })).toBeNull();
  });

  describe("search", () => {
    beforeEach(() => vi.useFakeTimers());
    afterEach(() => vi.useRealTimers());

    it("sends the search once typing stops, not per keystroke", () => {
      const onChange = renderBar();
      const input = screen.getByPlaceholderText(
        "Search by environment or agent name, repository or exact ID",
      );
      for (const text of ["r", "re", "ref", "refund"]) {
        fireEvent.change(input, { target: { value: text } });
        act(() => vi.advanceTimersByTime(100));
      }
      expect(onChange).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(300));
      expect(onChange).toHaveBeenCalledTimes(1);
      expect(onChange).toHaveBeenCalledWith({
        ...EMPTY_ENV_FILTERS,
        search: "refund",
      });
    });
    it("drops half-typed text when Clear is clicked before it was sent", () => {
      const onChange = renderBar({
        value: { ...EMPTY_ENV_FILTERS, status: "failed" },
      });
      const input = screen.getByPlaceholderText(
        "Search by environment or agent name, repository or exact ID",
      );
      fireEvent.change(input, { target: { value: "ab" } });
      fireEvent.click(screen.getByRole("button", { name: /^Clear/ }));
      act(() => vi.advanceTimersByTime(400));
      expect(input).toHaveValue("");
      expect(onChange).toHaveBeenCalledWith(EMPTY_ENV_FILTERS);
      expect(onChange).not.toHaveBeenCalledWith(
        expect.objectContaining({ search: "ab" }),
      );
    });
    it("caps search input and emitted value at 255 characters", () => {
      const onChange = renderBar();
      const input = screen.getByPlaceholderText(
        "Search by environment or agent name, repository or exact ID",
      );
      expect(input).toHaveAttribute("maxlength", "255");
      fireEvent.change(input, { target: { value: "a".repeat(300) } });
      expect(input).toHaveValue("a".repeat(255));
      act(() => vi.advanceTimersByTime(400));
      expect(onChange).toHaveBeenCalledTimes(1);
      expect(onChange).toHaveBeenCalledWith({
        ...EMPTY_ENV_FILTERS,
        search: "a".repeat(255),
      });
    });
    it("clamps an overlong search seeded from props to 255 characters", () => {
      const onChange = renderBar({
        value: { ...EMPTY_ENV_FILTERS, search: "b".repeat(300) },
      });
      const input = screen.getByPlaceholderText(
        "Search by environment or agent name, repository or exact ID",
      );
      expect(input).toHaveValue("b".repeat(255));
      act(() => vi.advanceTimersByTime(400));
      expect(onChange).toHaveBeenCalledWith({
        ...EMPTY_ENV_FILTERS,
        search: "b".repeat(255),
      });
    });
  });
});
