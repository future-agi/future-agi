import React from "react";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ManuallyCreateDataset from "../AddDatasetDrawer/ManuallyCreateDataset";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  notify: vi.fn(),
  navigate: vi.fn(),
  trackEvent: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    develop: {
      createDatasetManually: "/create-manual",
      getDatasetList: () => "/datasets",
    },
  },
}));
vi.mock("react-router", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: mocks.trackEvent,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: mocks.notify }));

const ROWS_ERROR = "Enter a whole number from 0 to 100.";
const COLUMNS_ERROR = "Give every column a unique, non-empty name";
const ROWS_HINT = "0 to 100 · type the values in the grid";

const rowsInput = () => screen.getByRole("spinbutton", { name: "Blank rows" });
const createButton = () =>
  screen.getByRole("button", { name: "Create dataset" });

const typeRows = (value) =>
  fireEvent.change(rowsInput(), { target: { value } });
const setColumnName = (position, value) =>
  fireEvent.change(
    screen.getByRole("textbox", { name: `Column ${position} name` }),
    { target: { value } },
  );
const pressEnter = (element) => fireEvent.keyDown(element, { key: "Enter" });

// A disabled button gets no hover, so its wrapper carries the tooltip.
const hoverCreate = async () => {
  fireEvent.mouseOver(createButton().parentElement);
  return screen.findByRole("tooltip");
};

// The mutation posts a few microtasks after a submit.
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const expectRowsAccepted = () => {
  expect(screen.queryByText(ROWS_ERROR)).not.toBeInTheDocument();
  expect(rowsInput()).toHaveAttribute("aria-invalid", "false");
  expect(createButton()).toBeEnabled();
};

const expectCreatedWith = async (rows) => {
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
  expect(mocks.post.mock.calls[0].slice(0, 2)).toEqual([
    "/create-manual",
    expect.objectContaining({
      dataset_name: "Refund review",
      number_of_rows: rows,
    }),
  ]);
  await settle();
};

const renderDialog = (name = "Refund review") =>
  render(
    <ManuallyCreateDataset
      open
      onClose={vi.fn()}
      refreshGrid={vi.fn()}
      initialName={name}
    />,
  );

describe("Blank rows in the blank-grid dialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({
      data: { result: { datasets: [{ dataset_id: "ds-1", name: "Taken" }] } },
    });
    mocks.post.mockResolvedValue({
      data: { result: { dataset_id: "ds-2" } },
    });
    mocks.notify.mockReturnValue({ undone: Promise.resolve(false) });
  });

  it("starts at 0 with the hint and no error", () => {
    renderDialog();

    expect(rowsInput()).toHaveValue(0);
    expect(screen.getByText(ROWS_HINT)).toBeInTheDocument();
    expectRowsAccepted();
  });

  it.each(["2.5", "0.5", "99.5", "-3", "-0.5"])(
    "explains on the field and the button why %s is refused",
    async (value) => {
      renderDialog();
      typeRows(value);

      // The typed number stays as it is; it is not rounded.
      expect(rowsInput()).toHaveValue(Number(value));
      expect(rowsInput()).toHaveAttribute("aria-invalid", "true");
      expect(rowsInput()).toHaveAccessibleDescription(ROWS_ERROR);
      expect(screen.getByText(ROWS_HINT)).toBeInTheDocument();
      expect(createButton()).toBeDisabled();
      expect(await hoverCreate()).toHaveTextContent(ROWS_ERROR);
    },
  );

  it("keeps a lone minus sign and refuses it until a number follows", () => {
    renderDialog();
    const input = rowsInput();
    Object.defineProperty(input, "validity", {
      configurable: true,
      value: { badInput: true },
    });
    typeRows("");

    expect(input).toHaveValue(null);
    expect(input).toHaveAccessibleDescription(ROWS_ERROR);
    expect(createButton()).toBeDisabled();

    delete input.validity;
    typeRows("3");
    expectRowsAccepted();
  });

  it("reads the field as 0 once a lone minus sign is erased", () => {
    renderDialog();
    const input = rowsInput();
    Object.defineProperty(input, "validity", {
      configurable: true,
      value: { badInput: true },
    });
    typeRows("");
    expect(createButton()).toBeDisabled();

    delete input.validity;
    fireEvent.input(input);

    expect(input).toHaveValue(0);
    expectRowsAccepted();
  });

  it("sends nothing when Enter is pressed with 2.5", async () => {
    renderDialog();
    typeRows("2.5");

    pressEnter(rowsInput());
    pressEnter(screen.getByDisplayValue("Refund review"));
    await settle();

    expect(mocks.trackEvent).not.toHaveBeenCalled();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("creates with 2 rows once 2.5 is corrected", async () => {
    renderDialog();
    typeRows("2.5");
    typeRows("2");

    expectRowsAccepted();
    fireEvent.click(createButton());
    await expectCreatedWith(2);
  });

  it("creates with Enter in the field once 2.5 is corrected", async () => {
    renderDialog();
    typeRows("2.5");
    pressEnter(rowsInput());
    typeRows("2");
    pressEnter(rowsInput());

    await expectCreatedWith(2);
  });

  it.each([
    ["accepts 0", "0", 0],
    ["accepts 100", "100", 100],
    ["reads an emptied field as 0", "", 0],
    ["lowers a number over 100 to 100", "250", 100],
  ])("%s", async (_, typed, rows) => {
    renderDialog();
    typeRows("2.5");
    typeRows(typed);

    expect(rowsInput()).toHaveValue(rows);
    expectRowsAccepted();
    fireEvent.click(createButton());
    await expectCreatedWith(rows);
  });

  it.each([
    ["blank", "2", ""],
    ["blank", "2.5", ""],
    ["repeated", "2", "Input"],
    ["repeated", "2.5", "Input"],
  ])("explains a %s column name with %s rows", async (_, rows, columnName) => {
    renderDialog();
    typeRows(rows);
    setColumnName(2, columnName);

    expect(createButton()).toBeDisabled();
    const tooltip = await hoverCreate();
    expect(tooltip).toHaveTextContent(COLUMNS_ERROR);
    expect(tooltip).not.toHaveTextContent(ROWS_ERROR);
  });

  describe("with 2.5 rows and another problem", () => {
    it("asks for a missing name first", async () => {
      renderDialog("");
      typeRows("2.5");

      expect(await hoverCreate()).toHaveTextContent(
        "Name the dataset to continue",
      );
    });

    it("reports a name that is taken first", async () => {
      renderDialog("Taken");
      typeRows("2.5");
      await screen.findByRole("button", { name: "Open it" });

      expect(await hoverCreate()).toHaveTextContent(
        'A dataset named "Taken" already exists.',
      );
    });

    it("asks for a column first", async () => {
      renderDialog();
      typeRows("2.5");
      setColumnName(1, "");
      setColumnName(2, "");

      expect(await hoverCreate()).toHaveTextContent("Add at least one column");
    });
  });
});
