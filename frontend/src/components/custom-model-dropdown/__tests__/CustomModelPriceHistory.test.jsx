import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import CustomModelPriceHistory from "../CustomModelPriceHistory";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    settings: {
      customModal: {
        customModelPrices: (id) => `/model-hub/custom_models/${id}/prices/`,
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const URL = "/model-hub/custom_models/model-1/prices/";
const PAST = {
  id: "p1",
  effective_from: "2020-01-01T00:00:00Z",
  input_token_cost: 1,
  output_token_cost: 2,
  cache_read_token_cost: null,
  cache_write_token_cost: null,
  reasoning_token_cost: null,
  created_at: "2020-01-01T00:00:00Z",
};
const CURRENT = {
  id: "p2",
  effective_from: "2021-06-01T00:00:00Z",
  input_token_cost: 3,
  output_token_cost: 4,
  cache_read_token_cost: 0.5,
  cache_write_token_cost: 0,
  reasoning_token_cost: 6,
  created_at: "2021-05-01T00:00:00Z",
};
const FUTURE = {
  id: "p3",
  effective_from: "2999-01-01T00:00:00Z",
  input_token_cost: 7,
  output_token_cost: 8,
  cache_read_token_cost: null,
  cache_write_token_cost: null,
  reasoning_token_cost: null,
  created_at: "2021-05-02T00:00:00Z",
};

const respond = (rows) => ({ data: { status: true, result: rows } });

const renderSection = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CustomModelPriceHistory modelId="model-1" />
    </QueryClientProvider>,
  );

const bodyRows = () =>
  within(screen.getByRole("table", { name: "Price history" }))
    .getAllByRole("row")
    .slice(1);

const fillAddForm = (values) => {
  Object.entries(values).forEach(([label, value]) => {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  });
};

describe("CustomModelPriceHistory", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockResolvedValue(respond([PAST, CURRENT, FUTURE]));
  });

  it("renders history rows ascending with stored-only labels for blank detail rates", async () => {
    axios.get.mockResolvedValue(respond([FUTURE, PAST, CURRENT]));
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    expect(axios.get).toHaveBeenCalledWith(URL);
    const [first, second, third] = bodyRows();
    expect(first).toHaveAttribute("data-price-id", "p1");
    expect(second).toHaveAttribute("data-price-id", "p2");
    expect(third).toHaveAttribute("data-price-id", "p3");
    expect(within(first).getAllByText("Not set")).toHaveLength(3);
    expect(
      within(first).queryByText(/Uses (input|output) rate/),
    ).not.toBeInTheDocument();
    // An explicit 0 is a real zero rate, not blank.
    expect(within(second).queryByText("Not set")).not.toBeInTheDocument();
    expect(within(second).getByText("0")).toBeInTheDocument();
    expect(within(second).getByText("0.5")).toBeInTheDocument();
    expect(
      screen.getAllByText(
        "Optional · stored only, not applied to span costs yet",
      ),
    ).toHaveLength(3);
    expect(screen.queryByText(/Blank uses/)).not.toBeInTheDocument();
  });

  it("marks only the price in effect now", async () => {
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    const [past, current, future] = bodyRows();
    expect(within(current).getByText("In effect")).toBeInTheDocument();
    expect(within(past).queryByText("In effect")).not.toBeInTheDocument();
    expect(within(future).queryByText("In effect")).not.toBeInTheDocument();
    expect(within(future).getByText("Scheduled")).toBeInTheDocument();
  });

  it("marks the earliest price when every price is in the future", async () => {
    axios.get.mockResolvedValue(respond([FUTURE]));
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(1));
    expect(within(bodyRows()[0]).getByText("In effect")).toBeInTheDocument();
  });

  it("has no edit or delete controls on rows", async () => {
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    bodyRows().forEach((row) => {
      expect(within(row).queryByRole("button")).not.toBeInTheDocument();
      expect(within(row).queryByRole("textbox")).not.toBeInTheDocument();
      expect(within(row).queryByRole("spinbutton")).not.toBeInTheDocument();
    });
  });

  it("submits the add-price payload and refreshes the list", async () => {
    axios.post.mockResolvedValue({ data: { status: true, result: {} } });
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    expect(axios.get).toHaveBeenCalledTimes(1);

    fillAddForm({
      "Effective from": "2030-02-03T04:05",
      "Input per 1M tokens": "1.5",
      "Output per 1M tokens": "0",
      "Cache read per 1M tokens": "0.25",
    });
    fireEvent.click(screen.getByRole("button", { name: "Add price" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(URL, {
      effective_from: new Date("2030-02-03T04:05").toISOString(),
      input_token_cost: 1.5,
      output_token_cost: 0,
      cache_read_token_cost: 0.25,
    });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
  });

  it("blocks submit when the date is missing or a rate is negative", async () => {
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    const add = screen.getByRole("button", { name: "Add price" });

    fillAddForm({ "Input per 1M tokens": "1", "Output per 1M tokens": "2" });
    fireEvent.click(add);
    expect(
      await screen.findByText("Effective date is required"),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();

    fillAddForm({
      "Effective from": "2030-02-03T04:05",
      "Reasoning per 1M tokens": "-1",
    });
    fireEvent.click(add);
    expect(
      await screen.findByText("Rate must be 0 or more"),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  describe("a start in the past", () => {
    const IN_PAGE_WORDS =
      /Choose the current time or a later one\. A price can't start in the past/;
    // The field's own format: local time, to the minute.
    const local = (time) => {
      const at = new Date(time);
      const two = (value) => String(value).padStart(2, "0");
      return `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}T${two(at.getHours())}:${two(at.getMinutes())}`;
    };
    const rates = {
      "Input per 1M tokens": "1",
      "Output per 1M tokens": "2",
    };

    it("is refused in the page's own words before anything is sent", async () => {
      renderSection();
      await waitFor(() => expect(bodyRows()).toHaveLength(3));
      fillAddForm({
        "Effective from": local(Date.now() - 24 * 60 * 60 * 1000),
        ...rates,
      });
      fireEvent.click(screen.getByRole("button", { name: "Add price" }));
      expect(await screen.findByText(IN_PAGE_WORDS)).toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();
    });

    it("takes the current minute, whose seconds are already over", async () => {
      axios.post.mockResolvedValue({ data: { status: true, result: {} } });
      renderSection();
      await waitFor(() => expect(bodyRows()).toHaveLength(3));
      fillAddForm({ "Effective from": local(Date.now()), ...rates });
      fireEvent.click(screen.getByRole("button", { name: "Add price" }));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    });

    it("never shows the server's instruction for API users", async () => {
      // BACKDATED_MESSAGE of model_hub/services/custom_model_prices.py in the
      // error body, as src/utils/axios rejects it (without a `response`).
      const message =
        "effective_from is in the past. Stored span costs do not change; send late_spans_only=true to price only spans that arrive late with a start time in that window.";
      axios.post.mockRejectedValue({
        status: false,
        type: "validation_error",
        code: "invalid",
        detail: message,
        message,
        error: message,
        result: message,
        statusCode: 400,
      });
      renderSection();
      await waitFor(() => expect(bodyRows()).toHaveLength(3));
      fillAddForm({ "Effective from": local(Date.now()), ...rates });
      fireEvent.click(screen.getByRole("button", { name: "Add price" }));
      expect(await screen.findByText(IN_PAGE_WORDS)).toBeInTheDocument();
      expect(screen.queryByText(/late_spans_only/)).not.toBeInTheDocument();
    });
  });

  it("shows the server validation error", async () => {
    axios.post.mockRejectedValue({
      response: {
        data: { message: "A price already exists for this effective time." },
      },
    });
    renderSection();
    await waitFor(() => expect(bodyRows()).toHaveLength(3));
    fillAddForm({
      "Effective from": "2030-02-03T04:05",
      "Input per 1M tokens": "1",
      "Output per 1M tokens": "2",
    });
    fireEvent.click(screen.getByRole("button", { name: "Add price" }));
    expect(
      await screen.findByText(
        "A price already exists for this effective time.",
      ),
    ).toBeInTheDocument();
  });
});
