import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import HeldOutPanel from "../HeldOutPanel";

const post = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return { ...actual, default: { ...actual.default, post } };
});

const field = (name: RegExp) => screen.getByRole("textbox", { name });
const start = () =>
  userEvent.click(screen.getByRole("button", { name: "Run blind evaluation" }));

const openForm = async (trains: "model" | "agent" = "model") => {
  render(
    <HeldOutPanel
      environmentId="env-1"
      defaultTrains={trains}
      evaluations={[]}
    />,
  );
  await userEvent.click(
    screen.getAllByRole("button", { name: /blind evaluation/i })[0],
  );
};

describe("starting a blind evaluation", () => {
  beforeEach(() => {
    post.mockReset();
    post.mockResolvedValue({ data: {} });
  });

  it("says what is missing under each field and moves to the first one", async () => {
    await openForm();
    await start();

    expect(
      await screen.findByText("Checkpoint ID is required."),
    ).toBeInTheDocument();
    expect(field(/Checkpoint ID/)).toHaveFocus();
    expect(field(/Checkpoint ID/)).toBeInvalid();
    expect(field(/Policy endpoint base URL/)).toHaveAccessibleDescription(
      "Policy endpoint base URL is required.",
    );
    expect(field(/Model name/)).toHaveAccessibleDescription(
      "Model name is required.",
    );
    expect(screen.getByLabelText(/Policy API key/)).toHaveAccessibleDescription(
      "Policy API key is required.",
    );
    expect(post).not.toHaveBeenCalled();
  });

  it("does not ask for a model name when the hosted agent is trained", async () => {
    await openForm("agent");
    await userEvent.type(field(/Checkpoint ID/), "step-100");
    await userEvent.type(
      field(/Policy endpoint base URL/),
      "https://policy.example.com/v1",
    );
    await userEvent.type(screen.getByLabelText(/Policy API key/), "test-key");
    await start();

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  });

  it("shows a refused start in the form, away from the fields", async () => {
    post.mockRejectedValue({ message: "The endpoint did not answer." });
    await openForm("agent");
    await userEvent.type(field(/Checkpoint ID/), "step-100");
    await userEvent.type(
      field(/Policy endpoint base URL/),
      "https://policy.example.com/v1",
    );
    await userEvent.type(screen.getByLabelText(/Policy API key/), "test-key");
    await start();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The endpoint did not answer.",
    );
    expect(field(/Checkpoint ID/)).toBeValid();
  });
});
