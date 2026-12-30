import { describe, expect, it, vi } from "vitest";
import { createRef } from "react";
import { act, fireEvent, render, waitFor } from "src/utils/test-utils";
import { QueryInput } from "../QueryInput";

const selectPhaseOption = async (utils, typed, nextPlaceholder) => {
  const input = utils.getByRole("combobox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: typed } });
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() =>
    expect(utils.getByRole("combobox")).toHaveAttribute(
      "placeholder",
      nextPlaceholder,
    ),
  );
};

const renderQueryInput = ({
  field,
  valueOptions = [],
  inputRef,
  ...queryInputProps
}) => {
  const onApply = vi.fn();
  const utils = render(
    <QueryInput
      ref={inputRef}
      filterFields={[field]}
      fieldMap={{ [field.value]: field }}
      onApply={onApply}
      valueOptions={valueOptions}
      {...queryInputProps}
    />,
  );
  return { onApply, utils };
};

describe("QueryInput field search", () => {
  it("reads _ - . as spaces, so trace_id finds Trace ID", async () => {
    const field = { value: "trace_id", label: "Trace ID", type: "string" };
    const { utils } = renderQueryInput({ field });
    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "trace_id" } });
    expect(await utils.findByText("Trace ID")).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "trace-i" } });
    expect(await utils.findByText("Trace ID")).toBeInTheDocument();
  });
});

describe("QueryInput explicit values", () => {
  it("commits typed text when sampled suggestions are fuzzy, not exact", async () => {
    const field = {
      value: "final_status",
      label: "Final status",
      type: "string",
    };
    const { onApply, utils } = renderQueryInput({
      field,
      valueOptions: ["Rechazado parcialmente"],
    });

    await selectPhaseOption(utils, "Final status", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Rechazado" } });
    expect(
      await utils.findByText("Rechazado parcialmente"),
    ).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "final_status",
        operator: "contains",
        value: "Rechazado",
      },
    ]);
  });

  it("commits the exact option even when an earlier suggestion is fuzzy", async () => {
    const field = {
      value: "final_status",
      label: "Final status",
      type: "string",
    };
    const { onApply, utils } = renderQueryInput({
      field,
      valueOptions: [
        { value: "Rechazado parcialmente", label: "Rechazado parcialmente" },
        { value: "Rechazado", label: "Rechazado" },
      ],
    });

    await selectPhaseOption(utils, "Final status", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Rechazado" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "final_status",
        operator: "contains",
        value: "Rechazado",
      },
    ]);
  });

  it.each([
    [false, "false"],
    [0, "0"],
  ])("preserves the typed option id %p", async (optionValue, typedValue) => {
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    const { onApply, utils } = renderQueryInput({
      field,
      valueOptions: [{ value: optionValue, label: typedValue }],
    });

    await selectPhaseOption(utils, "Custom value", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: typedValue } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "custom_value",
        operator: "contains",
        value: optionValue,
      },
    ]);
  });

  it("preserves the value type of the selected suggestion", async () => {
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    const { onApply, utils } = renderQueryInput({
      field,
      valueOptions: [
        { value: "1", label: "string one", type: "string" },
        { value: 1, label: "number one", type: "number" },
        { value: true, label: "boolean true", type: "boolean" },
      ],
    });

    await selectPhaseOption(utils, "Custom value", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");
    fireEvent.click(await utils.findByText("number one"));

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "custom_value",
        operator: "contains",
        value: 1,
        valueTypes: ["number"],
      },
    ]);
  });

  it("keeps an annotation choice value distinct from its display label", async () => {
    const field = {
      value: "annotation-label",
      label: "Annotation",
      type: "categorical",
      choices: [
        { value: "customer_refund", label: "Customer refund requested" },
      ],
      allowCustomValue: true,
    };
    const { onApply, utils } = renderQueryInput({ field });

    await selectPhaseOption(utils, "Annotation", "pick operator...");
    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "equals" } });
    fireEvent.click(await utils.findByRole("option", { name: /^equals$/i }));
    await waitFor(() =>
      expect(input).toHaveAttribute("placeholder", "type or pick value..."),
    );
    fireEvent.change(input, { target: { value: "customer_refund" } });
    fireEvent.click(await utils.findByText("Customer refund requested"));

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "annotation-label",
        operator: "equals",
        value: "customer_refund",
      },
    ]);
  });

  it("allows an exact stored-only annotation value beside configured choices", async () => {
    const field = {
      value: "annotation-label",
      label: "Annotation",
      type: "categorical",
      choices: [{ value: "configured", label: "Configured" }],
      allowCustomValue: true,
    };
    const { onApply, utils } = renderQueryInput({ field });

    await selectPhaseOption(utils, "Annotation", "pick operator...");
    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "equals" } });
    fireEvent.click(await utils.findByRole("option", { name: /^equals$/i }));
    await waitFor(() =>
      expect(input).toHaveAttribute("placeholder", "type or pick value..."),
    );
    fireEvent.change(input, { target: { value: "historical-only" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(onApply).toHaveBeenLastCalledWith([
      {
        field: "annotation-label",
        operator: "equals",
        value: "historical-only",
      },
    ]);
  });

  it("requests server search and the next value page", async () => {
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    const onValueSearchChange = vi.fn();
    const onLoadMoreValues = vi.fn();
    const { utils } = renderQueryInput({
      field,
      valueOptions: Array.from({ length: 12 }, (_, index) => ({
        value: `value-${index}`,
        label: `value-${index}`,
        type: "string",
      })),
      onValueSearchChange,
      onLoadMoreValues,
      hasMoreValues: true,
    });

    await selectPhaseOption(utils, "Custom value", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "value" } });
    expect(onValueSearchChange).toHaveBeenLastCalledWith(
      "value",
      "custom_value",
    );

    const listbox = await utils.findByRole("listbox");
    let scrollTop = 180;
    Object.defineProperties(listbox, {
      scrollTop: { configurable: true, get: () => scrollTop },
      clientHeight: { configurable: true, value: 220 },
      scrollHeight: { configurable: true, value: 400 },
    });
    fireEvent.scroll(listbox);
    fireEvent.scroll(listbox);
    fireEvent.scroll(listbox);
    expect(onLoadMoreValues).toHaveBeenCalledOnce();
    expect(utils.queryByText("Load more values")).not.toBeInTheDocument();

    await act(async () => Promise.resolve());
    scrollTop = 80;
    fireEvent.scroll(listbox);
    scrollTop = 180;
    fireEvent.scroll(listbox);
    expect(onLoadMoreValues).toHaveBeenCalledTimes(2);
  });

  it("keeps failed value pagination retryable without a selectable continuation row", async () => {
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    let resolvePage;
    const onLoadMoreValues = vi.fn(
      () => new Promise((resolve) => (resolvePage = resolve)),
    );
    const { utils } = renderQueryInput({
      field,
      valueOptions: [
        { value: "already-loaded", label: "already-loaded", type: "string" },
      ],
      onLoadMoreValues,
      hasMoreValues: true,
      valueLoadError: true,
    });

    await selectPhaseOption(utils, "Custom value", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");

    const retry = utils.getByRole("button", {
      name: "Retry loading values",
    });
    fireEvent.click(retry);
    fireEvent.click(retry);

    expect(onLoadMoreValues).toHaveBeenCalledOnce();
    expect(utils.queryByText("Load more values")).not.toBeInTheDocument();
    expect(
      utils.getByText(
        "More values could not be loaded. Loaded matches remain available.",
      ),
    ).toHaveAttribute("role", "status");

    await act(async () => resolvePage());
  });

  it("requests exact field search and advances field discovery near the list end", async () => {
    const field = {
      value: "final_status",
      label: "Final status",
      type: "string",
    };
    const onFieldSearchChange = vi.fn();
    const onLoadMoreFields = vi.fn();
    const { utils } = renderQueryInput({
      field,
      onFieldSearchChange,
      onLoadMoreFields,
      hasMoreFields: true,
    });

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "final" } });

    expect(onFieldSearchChange).toHaveBeenLastCalledWith("final");
    const listbox = await utils.findByRole("listbox");
    Object.defineProperties(listbox, {
      scrollTop: { configurable: true, value: 180 },
      clientHeight: { configurable: true, value: 220 },
      scrollHeight: { configurable: true, value: 400 },
    });
    fireEvent.scroll(listbox);
    fireEvent.scroll(listbox);
    expect(onLoadMoreFields).toHaveBeenCalledOnce();
    expect(utils.queryByText("Load more fields")).not.toBeInTheDocument();
    expect(input).toHaveValue("final");
  });

  it("fetches and preserves type when an existing token is edited", async () => {
    const inputRef = createRef();
    const onFieldChange = vi.fn();
    const onValueSearchChange = vi.fn();
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    const { utils } = renderQueryInput({
      field,
      inputRef,
      initialTokens: [
        {
          field: "custom_value",
          operator: "contains",
          value: 1,
          valueTypes: ["number"],
        },
      ],
      onFieldChange,
      onValueSearchChange,
    });

    fireEvent.click(utils.getByText("Custom value Contains 1"));

    expect(onFieldChange).toHaveBeenCalledWith("custom_value");
    expect(onValueSearchChange).toHaveBeenCalledWith("1", "custom_value");

    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([
      {
        field: "custom_value",
        operator: "contains",
        value: 1,
        valueTypes: ["number"],
      },
    ]);
  });

  it("drops stale type provenance when an edited value changes", () => {
    const inputRef = createRef();
    const field = {
      value: "custom_value",
      label: "Custom value",
      type: "string",
    };
    const { utils } = renderQueryInput({
      field,
      inputRef,
      initialTokens: [
        {
          field: "custom_value",
          operator: "contains",
          value: 1,
          valueTypes: ["number"],
        },
      ],
    });

    fireEvent.click(utils.getByText("Custom value Contains 1"));
    fireEvent.change(utils.getByRole("combobox"), {
      target: { value: "abc" },
    });

    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([
      {
        field: "custom_value",
        operator: "contains",
        value: "abc",
      },
    ]);
  });

  it("does not accept arbitrary text for fields with fixed choices", async () => {
    const inputRef = createRef();
    const field = {
      value: "status",
      label: "Status",
      type: "enum",
      choices: ["OK", "ERROR"],
    };
    const { onApply, utils } = renderQueryInput({ field, inputRef });

    await selectPhaseOption(utils, "Status", "pick operator...");
    await selectPhaseOption(utils, "Is", "pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "WARNING" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(onApply).not.toHaveBeenCalled();
    expect(input).toHaveAttribute("placeholder", "pick value...");
    expect(input).toHaveValue("WARNING");
    expect(inputRef.current.flushPartial()).toBeNull();
  });

  it("flushes only a case-insensitive exact fixed choice", async () => {
    const inputRef = createRef();
    const field = {
      value: "status",
      label: "Status",
      type: "enum",
      choices: ["OK", "ERROR"],
    };
    const { onApply, utils } = renderQueryInput({ field, inputRef });

    await selectPhaseOption(utils, "Status", "pick operator...");
    await selectPhaseOption(utils, "Is", "pick value...");

    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "ok" } });

    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([
      { field: "status", operator: "is_not", value: "OK" },
    ]);
    expect(onApply).not.toHaveBeenCalled();
  });
});

describe("QueryInput row groups and replay", () => {
  const owner = {
    value: "owner",
    label: "Owner",
    type: "string",
    rowGroup: "key",
  };
  const lead = {
    value: "lead",
    label: "Lead",
    type: "string",
    rowGroup: "key",
  };
  const kind = { value: "kind", label: "Kind", type: "string" };
  const renderFields = (fields, more = {}) =>
    render(
      <QueryInput
        filterFields={fields}
        fieldMap={Object.fromEntries(
          fields.map((field) => [field.value, field]),
        )}
        onApply={vi.fn()}
        initialTokens={[{ field: "owner", operator: "contains", value: "a" }]}
        {...more}
      />,
    );
  // The field list, opened by focusing the input.
  const fieldOptions = async (utils) => {
    fireEvent.focus(utils.getByRole("combobox"));
    await waitFor(() =>
      expect(
        document.querySelectorAll("[data-query-field-options-list] li").length,
      ).toBeGreaterThan(0),
    );
    return [
      ...document.querySelectorAll("[data-query-field-options-list] li"),
    ].map((item) => item.textContent);
  };
  const lists = (options, label) =>
    options.some((text) => text.startsWith(label));

  it("leaves out the fields of a group a token holds, and nothing without rowGroup", async () => {
    const ungrouped = [owner, lead, kind].map((field) => ({
      ...field,
      rowGroup: undefined,
    }));
    const without = renderFields(ungrouped);
    const all = await fieldOptions(without);
    for (const label of ["Owner", "Lead", "Kind"])
      expect(lists(all, label)).toBe(true);
    without.unmount();

    const grouped = renderFields([owner, lead, kind]);
    const left = await fieldOptions(grouped);
    expect(lists(left, "Owner")).toBe(false);
    expect(lists(left, "Lead")).toBe(false);
    expect(lists(left, "Kind")).toBe(true);
  });

  it("opens a token's group to it again while that token is edited", async () => {
    const utils = renderFields([owner, lead, kind]);
    fireEvent.click(utils.getByText("Owner Contains a"));
    // Back to the field: clear the value, then undo the operator and field.
    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.keyDown(input, { key: "Backspace" });
    fireEvent.keyDown(input, { key: "Backspace" });
    await waitFor(() =>
      expect(input).toHaveAttribute(
        "placeholder",
        "type to filter — e.g. field → operator → value",
      ),
    );
    const options = await fieldOptions(utils);
    expect(lists(options, "Owner")).toBe(true);
    expect(lists(options, "Lead")).toBe(true);
  });

  it("blocks session replay of the input only with blockReplay", () => {
    const blocked = "[data-sentry-block], .ph-no-capture";
    const without = renderFields([kind]);
    expect(without.getByRole("combobox").closest(blocked)).toBeNull();
    without.unmount();
    const withBlock = renderFields([kind], { blockReplay: true });
    const input = withBlock.getByRole("combobox");
    expect(input.closest("[data-sentry-block]")).not.toBeNull();
    expect(input.closest(".ph-no-capture")).not.toBeNull();
  });

  it("takes a token field's group from heldRowGroups when the list has no such field", async () => {
    // A token on a field typed on a Basic row: the list does not carry it.
    const typedToken = [
      { field: "typed.lead", operator: "contains", value: "a" },
    ];
    const without = renderFields([owner, kind], { initialTokens: typedToken });
    expect(lists(await fieldOptions(without), "Owner")).toBe(true);
    without.unmount();

    const held = renderFields([owner, kind], {
      initialTokens: typedToken,
      heldRowGroups: { "typed.lead": "key" },
    });
    const options = await fieldOptions(held);
    expect(lists(options, "Owner")).toBe(false);
    expect(lists(options, "Kind")).toBe(true);
  });

  // A pick-several field with a row group, holding one "in" token.
  const LIST_OPS = [
    { value: "in", label: "Is one of" },
    { value: "not_in", label: "Excludes" },
  ];
  const tag = { value: "tag", label: "Tag", type: "string", rowGroup: "tag" };
  const tagToken = [{ field: "tag", operator: "in", value: ["a"] }];
  const renderTags = (field, more = {}) => {
    const onApply = vi.fn();
    const utils = renderFields([field, kind], {
      initialTokens: tagToken,
      getOperators: () => LIST_OPS,
      onApply,
      ...more,
    });
    return { onApply, utils };
  };
  // Tag, an operator, then a typed value and Enter.
  const commitTag = async (utils, operator, typed) => {
    await selectPhaseOption(utils, "Tag", "pick operator...");
    await selectPhaseOption(utils, operator, "type or pick value...");
    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: typed } });
    fireEvent.keyDown(input, { key: "Enter" });
  };

  it("keeps a multiValue field listed while its own list token holds its group", async () => {
    const without = renderTags(tag);
    expect(lists(await fieldOptions(without.utils), "Tag")).toBe(false);
    without.utils.unmount();

    const multi = renderTags({ ...tag, multiValue: true });
    expect(lists(await fieldOptions(multi.utils), "Tag")).toBe(true);
    multi.utils.unmount();

    // Held by another field of its group, or on another operator, it is not.
    const tagLead = { value: "lead", label: "Lead", type: "string", rowGroup: "tag" };
    const other = render(
      <QueryInput
        filterFields={[{ ...tag, multiValue: true }, tagLead, kind]}
        fieldMap={{ tag: { ...tag, multiValue: true }, lead: tagLead, kind }}
        onApply={vi.fn()}
        getOperators={() => LIST_OPS}
        initialTokens={[{ field: "lead", operator: "in", value: ["x"] }]}
      />,
    );
    expect(lists(await fieldOptions(other), "Tag")).toBe(false);
    other.unmount();
    const excluded = renderTags(
      { ...tag, multiValue: true },
      { initialTokens: [{ field: "tag", operator: "not_in", value: ["a"] }] },
    );
    expect(lists(await fieldOptions(excluded.utils), "Tag")).toBe(false);
  });

  it("adds a multiValue field's next value to its list token, once, and × takes the token with every value", async () => {
    const { onApply, utils } = renderTags({ ...tag, multiValue: true });
    await commitTag(utils, "one of", "b");
    await waitFor(() =>
      expect(onApply).toHaveBeenLastCalledWith([
        { field: "tag", operator: "in", value: ["a", "b"] },
      ]),
    );
    // Still one token, its values joined as a row's list is.
    expect(utils.getByText("Tag Is one of a – b")).toBeInTheDocument();
    // A value the list holds is not added twice.
    await commitTag(utils, "one of", "a");
    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(2));
    expect(onApply).toHaveBeenLastCalledWith([
      { field: "tag", operator: "in", value: ["a", "b"] },
    ]);
    fireEvent.click(
      utils
        .getByText("Tag Is one of a – b")
        .closest(".MuiChip-root")
        .querySelector(".MuiChip-deleteIcon"),
    );
    expect(onApply).toHaveBeenLastCalledWith([]);
  });

  it("adds a token of its own on another operator, and for a multiValue field with no row group", async () => {
    const multi = renderTags({ ...tag, multiValue: true });
    await commitTag(multi.utils, "Excludes", "b");
    await waitFor(() => expect(multi.onApply).toHaveBeenCalledTimes(1));
    // As before: the panel turns the first token of the group into a row and
    // names the other as left out.
    expect(multi.onApply).toHaveBeenLastCalledWith([
      ...tagToken,
      { field: "tag", operator: "not_in", value: "b" },
    ]);
    multi.utils.unmount();

    // With no row group every token is a filter of its own, as before.
    const ungrouped = renderTags({ ...tag, multiValue: true, rowGroup: undefined });
    await commitTag(ungrouped.utils, "one of", "b");
    await waitFor(() => expect(ungrouped.onApply).toHaveBeenCalledTimes(1));
    expect(ungrouped.onApply).toHaveBeenLastCalledWith([
      ...tagToken,
      { field: "tag", operator: "in", value: "b" },
    ]);
  });

  it("joins the list token on a flushed value too", async () => {
    const inputRef = createRef();
    const { onApply, utils } = renderTags(
      { ...tag, multiValue: true },
      { ref: inputRef },
    );
    await selectPhaseOption(utils, "Tag", "pick operator...");
    await selectPhaseOption(utils, "one of", "type or pick value...");
    fireEvent.change(utils.getByRole("combobox"), { target: { value: "c" } });
    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([{ field: "tag", operator: "in", value: ["a", "c"] }]);
    expect(onApply).not.toHaveBeenCalled();
  });
});

// Each opt-in below changes nothing unless set, so each test also runs the
// input without it.
describe("QueryInput fixed values, case, value labels and reset", () => {
  const valueStatus = () => document.querySelector("[data-query-value-status]");
  // An agent field whose options the screen reads itself, none loaded yet.
  const agentField = (more = {}) => ({
    value: "agent",
    label: "Agent",
    type: "enum",
    allowCustomValue: false,
    ...more,
  });
  const toValuePhase = async (utils, nextPlaceholder) => {
    await selectPhaseOption(utils, "Agent", "pick operator...");
    await selectPhaseOption(utils, "Is not", nextPlaceholder);
    return utils.getByRole("combobox");
  };

  it("never takes typed text for a fixedValues field, even with no options", async () => {
    const without = renderQueryInput({ field: agentField() });
    let input = await toValuePhase(without.utils, "type or pick value...");
    fireEvent.change(input, { target: { value: "Reader" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(without.onApply).toHaveBeenCalledTimes(1));
    expect(without.onApply).toHaveBeenLastCalledWith([
      { field: "agent", operator: "is_not", value: "Reader" },
    ]);
    without.utils.unmount();

    const inputRef = createRef();
    const fixed = renderQueryInput({
      field: agentField({ fixedValues: true }),
      inputRef,
    });
    input = await toValuePhase(fixed.utils, "pick value...");
    fireEvent.change(input, { target: { value: "Reader" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(fixed.onApply).not.toHaveBeenCalled();
    expect(input).toHaveValue("Reader");
    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toBeNull();
    // With nothing listed, the input says so.
    expect(valueStatus()).toHaveTextContent("No values found");
  });

  it("shows a fixedValues field's loading, empty and failed words, with Retry through the field", async () => {
    const statusProps = {
      valuesLoading: false,
      valuesFailed: true,
      onValuesRetry: vi.fn(),
      noValuesText: "No agents yet",
    };
    const without = renderQueryInput({ field: agentField(statusProps) });
    await toValuePhase(without.utils, "type or pick value...");
    expect(valueStatus()).toBeNull();
    expect(without.utils.queryByRole("button", { name: "Retry" })).toBeNull();
    without.utils.unmount();

    const onValuesRetry = vi.fn();
    const failed = renderQueryInput({
      field: agentField({ ...statusProps, fixedValues: true, onValuesRetry }),
    });
    await toValuePhase(failed.utils, "pick value...");
    expect(valueStatus()).toHaveTextContent(
      "Suggestions are temporarily unavailable. Retry.",
    );
    expect(valueStatus()).not.toHaveTextContent(/exact value/);
    expect(valueStatus().closest("[role='status']")).not.toBeNull();
    fireEvent.click(failed.utils.getByRole("button", { name: "Retry" }));
    expect(onValuesRetry).toHaveBeenCalledOnce();
    failed.utils.unmount();

    const empty = renderQueryInput({
      field: agentField({
        ...statusProps,
        fixedValues: true,
        valuesFailed: false,
      }),
    });
    await toValuePhase(empty.utils, "pick value...");
    expect(valueStatus()).toHaveTextContent("No agents yet");
    expect(empty.utils.queryByRole("button", { name: "Retry" })).toBeNull();
    empty.utils.unmount();

    const loading = renderQueryInput({
      field: agentField({
        ...statusProps,
        fixedValues: true,
        valuesLoading: true,
      }),
    });
    await toValuePhase(loading.utils, "loading values...");
    expect(valueStatus()).toHaveTextContent("Loading values…");
  });

  it("keeps typed text that differs from an option only in case when the field is caseSensitive", async () => {
    const tagField = (more = {}) => ({
      value: "tag",
      label: "Tag",
      type: "enum",
      choices: ["Finance"],
      allowCustomValue: true,
      ...more,
    });
    const commitFinance = async ({ onApply, utils }) => {
      await selectPhaseOption(utils, "Tag", "pick operator...");
      await selectPhaseOption(utils, "Is not", "type or pick value...");
      const input = utils.getByRole("combobox");
      fireEvent.change(input, { target: { value: "finance" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
      return onApply.mock.lastCall[0][0].value;
    };
    const without = renderQueryInput({ field: tagField() });
    expect(await commitFinance(without)).toBe("Finance");
    without.utils.unmount();

    const exact = renderQueryInput({
      field: tagField({ caseSensitive: true }),
    });
    expect(await commitFinance(exact)).toBe("finance");
    exact.utils.unmount();

    // The exact case still picks the option.
    const same = renderQueryInput({ field: tagField({ caseSensitive: true }) });
    await selectPhaseOption(same.utils, "Tag", "pick operator...");
    await selectPhaseOption(same.utils, "Is not", "type or pick value...");
    const input = same.utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "Finance" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(same.onApply).toHaveBeenCalledTimes(1));
    expect(same.onApply.mock.lastCall[0][0].value).toBe("Finance");
  });

  it("edits a label-mapped token by its label and keeps its own value", () => {
    // Two agents share a name; the token is the second one.
    const agents = [
      { value: "a1", label: "Reader" },
      { value: "a2", label: "Reader" },
    ];
    const token = [{ field: "agent", operator: "is", value: ["a2"] }];
    const without = renderQueryInput({
      field: agentField({ choices: agents }),
      initialTokens: token,
    });
    fireEvent.click(without.utils.getByText("Agent Is a2"));
    expect(without.utils.getByRole("combobox")).toHaveValue("a2");
    without.utils.unmount();

    const inputRef = createRef();
    const onValueSearchChange = vi.fn();
    const labelled = renderQueryInput({
      field: agentField({
        choices: agents,
        choiceLabels: { a1: "Reader", a2: "Reader" },
        fixedValues: true,
      }),
      initialTokens: token,
      inputRef,
      onValueSearchChange,
    });
    fireEvent.click(labelled.utils.getByText("Agent Is Reader"));
    // The input shows the name, never the id.
    expect(labelled.utils.getByRole("combobox")).toHaveValue("Reader");
    expect(onValueSearchChange).toHaveBeenLastCalledWith("Reader", "agent");
    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([{ field: "agent", operator: "is", value: "a2" }]);
  });

  it("commits the option the keyboard moved to while a label-mapped token is edited", async () => {
    const agents = [
      { value: "a1", label: "Reader" },
      { value: "a2", label: "Proofreader" },
    ];
    const onApply = vi.fn();
    const { utils } = renderQueryInput({
      field: agentField({
        choices: agents,
        choiceLabels: { a1: "Reader", a2: "Proofreader" },
        fixedValues: true,
      }),
      initialTokens: [{ field: "agent", operator: "is", value: ["a1"] }],
      onApply,
    });
    fireEvent.click(utils.getByText("Agent Is Reader"));
    const input = utils.getByRole("combobox");
    expect(input).toHaveValue("Reader");
    fireEvent.focus(input);
    const listbox = await utils.findByRole("listbox");
    expect(listbox).toHaveTextContent("Proofreader");
    // Both names contain "reader"; the highlight starts on the first one.
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(onApply).toHaveBeenCalled());
    const [applied] = onApply.mock.lastCall[0];
    expect(applied.field).toBe("agent");
    expect([].concat(applied.value)).toEqual(["a2"]);
  });

  it("keeps the edited token's own option on Enter when its label is left as it was", async () => {
    const agents = [
      { value: "a1", label: "Proofreader" },
      { value: "a2", label: "Reader" },
    ];
    const onApply = vi.fn();
    const { utils } = renderQueryInput({
      field: agentField({
        choices: agents,
        choiceLabels: { a1: "Proofreader", a2: "Reader" },
        fixedValues: true,
      }),
      initialTokens: [{ field: "agent", operator: "is", value: ["a2"] }],
      onApply,
    });
    fireEvent.click(utils.getByText("Agent Is Reader"));
    const input = utils.getByRole("combobox");
    expect(input).toHaveValue("Reader");
    fireEvent.focus(input);
    const listbox = await utils.findByRole("listbox");
    // Proofreader is listed first and holds the automatic highlight.
    expect(listbox).toHaveTextContent("Proofreader");
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(onApply).toHaveBeenCalled());
    const [applied] = onApply.mock.lastCall[0];
    expect(applied.field).toBe("agent");
    expect([].concat(applied.value)).toEqual(["a2"]);
  });

  it("commits the option the pointer moved to while a label-mapped token is edited", async () => {
    const agents = [
      { value: "a1", label: "Reader" },
      { value: "a2", label: "Proofreader" },
    ];
    const onApply = vi.fn();
    const { utils } = renderQueryInput({
      field: agentField({
        choices: agents,
        choiceLabels: { a1: "Reader", a2: "Proofreader" },
        fixedValues: true,
      }),
      initialTokens: [{ field: "agent", operator: "is", value: ["a1"] }],
      onApply,
    });
    fireEvent.click(utils.getByText("Agent Is Reader"));
    const input = utils.getByRole("combobox");
    fireEvent.focus(input);
    await utils.findByRole("listbox");
    const proofreader = utils
      .getAllByRole("option")
      .find((option) => option.textContent.includes("Proofreader"));
    expect(proofreader).toBeTruthy();
    // MUI moves the highlight on pointer movement over an option.
    fireEvent.mouseOver(proofreader);
    fireEvent.mouseMove(proofreader);
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(onApply).toHaveBeenCalled());
    const [applied] = onApply.mock.lastCall[0];
    expect(applied.field).toBe("agent");
    expect([].concat(applied.value)).toEqual(["a2"]);
  });

  it("lists a plain-string choice by its label while its token is edited", async () => {
    const inputRef = createRef();
    const { utils } = renderQueryInput({
      field: {
        value: "output",
        label: "Output",
        type: "enum",
        choices: ["pass_fail", "score"],
        choiceLabels: { pass_fail: "Pass/Fail", score: "Score" },
      },
      initialTokens: [{ field: "output", operator: "is", value: "pass_fail" }],
      inputRef,
    });
    fireEvent.click(utils.getByText("Output Is Pass/Fail"));
    const input = utils.getByRole("combobox");
    expect(input).toHaveValue("Pass/Fail");
    // The label finds the option, which reads by its label too.
    fireEvent.focus(input);
    const listbox = await utils.findByRole("listbox");
    expect(listbox).toHaveTextContent("Pass/Fail");
    expect(listbox).not.toHaveTextContent("Score");
    let flushed;
    act(() => {
      flushed = inputRef.current.flushPartial();
    });
    expect(flushed).toEqual([
      { field: "output", operator: "is", value: "pass_fail" },
    ]);
  });

  it("takes initialTokens again on a new resetKey, even when they read the same", async () => {
    const field = { value: "kind", label: "Kind", type: "string" };
    const initialTokens = [{ field: "kind", operator: "contains", value: "a" }];
    const onApply = vi.fn();
    const ui = (more = {}) => (
      <QueryInput
        filterFields={[field]}
        fieldMap={{ kind: field }}
        onApply={onApply}
        initialTokens={[...initialTokens]}
        {...more}
      />
    );
    const utils = render(ui({ resetKey: 0 }));
    await selectPhaseOption(utils, "Kind", "pick operator...");
    await selectPhaseOption(utils, "Contains", "type or pick value...");
    const input = utils.getByRole("combobox");
    fireEvent.change(input, { target: { value: "b" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
    expect(utils.getByText("Kind Contains b")).toBeInTheDocument();

    // The parent keeps its tokens as they were: the same key keeps "b".
    utils.rerender(ui({ resetKey: 0 }));
    expect(utils.getByText("Kind Contains b")).toBeInTheDocument();
    // A new reset key replaces the tokens with initialTokens.
    utils.rerender(ui({ resetKey: 1 }));
    await waitFor(() =>
      expect(utils.queryByText("Kind Contains b")).toBeNull(),
    );
    expect(utils.getByText("Kind Contains a")).toBeInTheDocument();
  });
});
