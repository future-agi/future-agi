import React from "react";
import PropTypes from "prop-types";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { handleError } from "src/utils/queryErrorHandler";
import BillingDetails from "../BillingDetails";

const READ = "/usage/get-billing-details/";
const WRITE = "/usage/update-billing-details/";
const state = vi.hoisted(() => ({ orgLevel: 15, get: vi.fn(), post: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.orgLevel }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => state.get(...args),
      post: (...args) => state.post(...args),
    },
  };
});

const DETAILS = {
  name: "Jo Sample",
  email: "invoices@example.com",
  company: "Example GmbH",
  billing_address1: "Hafenstr. 1",
  billing_address2: null,
  city: "Bremen",
  state: null,
  country: "DE",
  postal_code: "28195",
  tax_id: "DE123456789",
};
let stored;

function Providers({ children }) {
  const [client] = React.useState(
    () =>
      new QueryClient({
        queryCache: new QueryCache({ onError: handleError }),
        mutationCache: new MutationCache({ onError: handleError }),
        defaultOptions: { queries: { retry: false } },
      }),
  );
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Providers.propTypes = { children: PropTypes.node };

const show = () =>
  render(
    <Providers>
      <BillingDetails />
    </Providers>,
  );
const shown = (label) =>
  screen.getByText(label, { selector: "dt" }).nextElementSibling.textContent;

async function openForm() {
  show();
  const edit = await screen.findByRole("button", { name: "Edit details" });
  await waitFor(() => expect(edit).toBeEnabled());
  await userEvent.click(edit);
  return within(await screen.findByRole("dialog"));
}
const save = (dialog) =>
  userEvent.click(dialog.getByRole("button", { name: "Save details" }));
async function retype(dialog, label, text) {
  const input = dialog.getByLabelText(label);
  await userEvent.clear(input);
  if (text) await userEvent.type(input, text);
}

beforeEach(() => {
  vi.clearAllMocks();
  state.orgLevel = 15;
  stored = { ...DETAILS };
  // The server's reply to a read, and to a save: a message, not the details.
  state.get.mockImplementation(async (url) => {
    expect(url).toBe(READ);
    return {
      data: {
        status: "success",
        billing_info: stored,
        result: { ...stored, hard_cap_usd: null },
      },
    };
  });
  state.post.mockImplementation(async (_url, patch) => {
    stored = { ...stored, ...patch };
    return {
      data: {
        status: true,
        result: { message: "Billing details updated successfully." },
      },
    };
  });
});
afterEach(() => setRealBackendForTests(null));

describe("Billing details", () => {
  it("shows the stored details, and Not set for what is missing", async () => {
    stored = { ...DETAILS, name: null, tax_id: "" };
    show();
    expect(await screen.findByText("Example GmbH")).toBeInTheDocument();
    expect(shown("Contact name")).toBe("Not set");
    expect(shown("Billing email")).toBe("invoices@example.com");
    expect(shown("Address")).toBe("Hafenstr. 1, Bremen, 28195, Germany");
    expect(shown("Tax ID")).toBe("Not set");
  });

  it("shows them also when the reply holds only billing_info", async () => {
    state.get.mockResolvedValue({
      data: { status: "success", billing_info: DETAILS },
    });
    show();
    expect(await screen.findByText("Example GmbH")).toBeInTheDocument();
    expect(shown("Tax ID")).toBe("DE123456789");
  });

  it("is there on a real build", async () => {
    setRealBackendForTests(true);
    show();
    expect(await screen.findByText("Example GmbH")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit details" })).toBeEnabled();
  });

  it("sends the changed fields alone, by the names the server takes", async () => {
    const dialog = await openForm();
    const button = dialog.getByRole("button", { name: "Save details" });
    expect(button).toBeDisabled();

    await retype(dialog, "Company", " Example AG ");
    await retype(dialog, "Billing email", "money@example.com");
    await retype(dialog, "Address", "Domshof 2");
    await retype(dialog, "Address, second line", "3rd floor");
    await retype(dialog, "City", "Zurich");
    await retype(dialog, "Postal code", "8001");
    await retype(dialog, "State or region", "ZH");
    await retype(dialog, "Tax ID", "CHE-123.456.789 MWST");
    await userEvent.click(dialog.getByRole("combobox", { name: "Country" }));
    await userEvent.clear(dialog.getByRole("combobox", { name: "Country" }));
    await userEvent.type(
      dialog.getByRole("combobox", { name: "Country" }),
      "switz",
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "Switzerland" }),
    );
    await save(dialog);

    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    const [url, data] = state.post.mock.calls[0];
    expect(url).toBe(WRITE);
    expect(data).toEqual({
      company: "Example AG",
      email: "money@example.com",
      billing_address1: "Domshof 2",
      billing_address2: "3rd floor",
      city: "Zurich",
      postal_code: "8001",
      state: "ZH",
      country: "CH",
      tax_id: "CHE-123.456.789 MWST",
    });
    const { properties } =
      OPENAPI_CONTRACT.definitions.UpdateBillingDetailsV2Request;
    expect(Object.keys(properties)).toEqual(
      expect.arrayContaining(Object.keys(data)),
    );
  });

  it("shows what was saved and keeps the other details while it reads again", async () => {
    const dialog = await openForm();
    await retype(dialog, "City", "Hamburg");
    state.get.mockReturnValue(new Promise(() => {}));
    await save(dialog);

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.post).toHaveBeenCalledWith(WRITE, { city: "Hamburg" });
    expect(shown("Address")).toBe("Hafenstr. 1, Hamburg, 28195, Germany");
    expect(shown("Company")).toBe("Example GmbH");
    expect(shown("Tax ID")).toBe("DE123456789");
    expect(enqueueSnackbar).toHaveBeenCalledWith("Billing details saved", {
      variant: "success",
    });
  });

  it("empties a field that was cleared", async () => {
    const dialog = await openForm();
    await retype(dialog, "Tax ID", "");
    await save(dialog);
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith(WRITE, { tax_id: "" }),
    );
    await waitFor(() => expect(shown("Tax ID")).toBe("Not set"));
  });

  it("keeps a country that is stored in other words until it is changed", async () => {
    stored = { ...DETAILS, country: "Deutschland" };
    const dialog = await openForm();
    expect(dialog.getByRole("combobox", { name: "Country" })).toHaveValue(
      "Deutschland",
    );
    await retype(dialog, "City", "Hamburg");
    await save(dialog);
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith(WRITE, { city: "Hamburg" }),
    );
  });

  it("says why a save was refused inside the form and keeps what was typed", async () => {
    const reason =
      '"DE1" is not a tax number of Germany. It begins with the letters of the country, such as DE123456789.';
    state.post.mockRejectedValue({ result: reason, statusCode: 400 });
    const dialog = await openForm();
    await retype(dialog, "Tax ID", "DE1");
    await save(dialog);

    expect(await dialog.findByText(reason)).toBeInTheDocument();
    expect(dialog.getByLabelText("Tax ID")).toHaveValue("DE1");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("puts a refusal that names a field beside that field", async () => {
    state.post.mockRejectedValue({
      result: "Enter a valid email address.",
      details: { email: ["Enter a valid email address."] },
      statusCode: 400,
    });
    const dialog = await openForm();
    await retype(dialog, "Billing email", "nobody");
    await save(dialog);

    await waitFor(() =>
      expect(
        dialog.getByLabelText("Billing email"),
      ).toHaveAccessibleDescription("Enter a valid email address."),
    );
    expect(dialog.queryByRole("alert")).toBeNull();
  });

  it("keeps the form open when the server asks to look at the tax ID again", async () => {
    const asks = '"00123" has not the usual form of a tax number of Morocco.';
    state.post.mockResolvedValueOnce({
      data: { status: true, result: { message: "ok", tax_id_note: asks } },
    });
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "Edit details" }),
    );
    const form = within(screen.getByRole("dialog"));
    expect(
      form.getByText("The tax number of your company in Germany."),
    ).toBeInTheDocument();
    await userEvent.clear(form.getByLabelText("Tax ID"));
    await userEvent.type(form.getByLabelText("Tax ID"), "00123");
    await userEvent.click(form.getByRole("button", { name: "Save details" }));

    expect(await form.findByText(asks)).toBeInTheDocument();
    expect(form.getByRole("button", { name: "Save details" })).toBeDisabled();
    await userEvent.click(form.getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("opens the form for who comes from the window of a purchase", async () => {
    window.location.hash = "#billing-details";
    show();

    const form = within(await screen.findByRole("dialog"));
    expect(form.getByLabelText("Company")).toHaveValue("Example GmbH");
    window.location.hash = "";
  });

  it("asks for the country of a tax ID before it sends it", async () => {
    stored = { ...DETAILS, country: null, tax_id: null };
    const dialog = await openForm();
    await retype(dialog, "Tax ID", "DE123456789");
    await save(dialog);
    expect(
      dialog.getByText("Choose the country of the tax ID."),
    ).toBeInTheDocument();
    expect(state.post).not.toHaveBeenCalled();
  });

  it("shows a member the details, and why they cannot be changed", async () => {
    state.orgLevel = 3;
    show();
    expect(await screen.findByText("Example GmbH")).toBeInTheDocument();
    const edit = screen.getByRole("button", { name: "Edit details" });
    expect(edit).toBeDisabled();
    expect(edit).toHaveAccessibleDescription(
      "Only an organization Owner or Admin can change the billing details.",
    );
  });

  it("offers a retry, no empty details, when they couldn't be read", async () => {
    state.get.mockRejectedValueOnce({ statusCode: 500, message: "no" });
    show();
    expect(
      await screen.findByText("Billing details couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Not set")).toBeNull();
    expect(screen.getByRole("button", { name: "Edit details" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(await screen.findByText("Example GmbH")).toBeInTheDocument();
  });

  it("is not there where the server has no billing details", async () => {
    state.get.mockRejectedValue({ statusCode: 404 });
    show();
    await waitFor(() =>
      expect(screen.queryByTestId("billing-details")).toBeNull(),
    );
  });
});
