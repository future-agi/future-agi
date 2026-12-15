/* eslint-disable react/prop-types */
// New dataset > Generate synthetic data > column properties. A user can name
// a property of their own ("Add New Property"); it joins the column's
// properties and is sent to the generator with the rest.
import React from "react";
import { FormProvider, useForm } from "react-hook-form";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import PropertyFields from "../PropertyFields";

// PropertyFields' own imports, stubbed so only the component itself renders.
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", async () => {
  const { Controller } = await import("react-hook-form");
  return {
    default: ({ control, fieldName, placeholder }) => (
      <Controller
        control={control}
        name={fieldName}
        render={({ field }) => <input placeholder={placeholder} {...field} />}
      />
    ),
  };
});
vi.mock("../CategoricalFields", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

const theme = createTheme({ palette: palette("light") });

// newProps MUST be one stable array. PropertyFields defaults it to `[]` (a new
// array every render) and runs useEffect([newProps]) -> setOptions, so leaving
// it out re-renders forever inside act() and hangs the worker. The real caller
// passes the column's array from state (CreateSyntheticDataView useState ->
// AddColumnForm newProps[index] -> AddColumnField), stable in the same way.
const NO_NEW_PROPS = [];
const DEFAULT_VALUES = {
  columns: [{ name: "question", data_type: "text", property: [] }],
};

const form = { current: null };

function Harness() {
  const methods = useForm({ defaultValues: DEFAULT_VALUES });
  form.current = methods;
  return (
    <ThemeProvider theme={theme}>
      <FormProvider {...methods}>
        <PropertyFields
          control={methods.control}
          nestIndex={0}
          newProps={NO_NEW_PROPS}
        />
      </FormProvider>
    </ThemeProvider>
  );
}

afterEach(() => {
  cleanup();
  form.current = null;
});

describe("PropertyFields: Add New Property", () => {
  it("shows Add New Property enabled", () => {
    render(<Harness />);
    expect(
      screen.getByRole("button", { name: "Add New Property" }),
    ).toBeEnabled();
    expect(screen.queryByText("Not available in this release")).toBeNull();
  });

  it("keeps Add more properties working next to it", () => {
    render(<Harness />);
    const addMore = screen.getByRole("button", { name: "Add more properties" });
    expect(addMore).toBeEnabled();
    fireEvent.click(addMore);
    expect(form.current.getValues("columns.0.property")).toHaveLength(1);
  });

  it("opens the dialog and adds the named property to the column", async () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "Add New Property" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Enter property name"), {
      target: { value: "  tone  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() =>
      expect(form.current.getValues("columns.0.property")).toEqual([
        expect.objectContaining({ type: "tone", value: "" }),
      ]),
    );
  });

  it("will not create a property without a name", async () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "Add New Property" }));
    await screen.findByRole("dialog");
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(form.current.getValues("columns.0.property")).toHaveLength(0);
  });
});
