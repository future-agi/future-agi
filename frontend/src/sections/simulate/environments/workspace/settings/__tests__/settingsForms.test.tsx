import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import SettingsPanel from "../SettingsPanel";

const { rename, updateDomains } = vi.hoisted(() => ({
  rename: vi.fn(),
  updateDomains: vi.fn(),
}));
vi.mock(
  "src/api/simulate-environments/harnessEnvironments",
  async (importOriginal) => ({
    ...(await importOriginal<object>()),
    getHarnessEnvironment: vi.fn(() => new Promise(() => {})),
    renameHarnessEnvironment: rename,
    updateHarnessEnvironmentEgressDomains: updateDomains,
  }),
);

const detail = (name: string, domains: string[]) => ({
  id: "env-1",
  overview: { id: "env-1", name },
  settings: { agent: {}, security: { allowed_egress_domains: domains } },
});

const renderPanel = () => {
  const client = new QueryClient();
  const serve = (name: string, domains: string[]) =>
    client.setQueryData(harnessEnvironmentKey("env-1"), detail(name, domains));
  serve("Ride booking", ["api.acme.com"]);
  render(
    <QueryClientProvider client={client}>
      <SettingsPanel env={{ id: "env-1", name: "job-name" }} backed />
    </QueryClientProvider>,
  );
  return {
    user: userEvent.setup(),
    refetch: async (name: string, domains: string[]) => {
      // The query tells its readers in a timer.
      await act(async () => {
        serve(name, domains);
        await new Promise((resolve) => setTimeout(resolve, 10));
      });
    },
  };
};

const FIELDS = [
  {
    field: "Environment name",
    button: "Rename",
    busy: "Renaming…",
    served: "Ride booking",
    refetched: "Ride booking v2",
    typed: "  Airport rides ",
    sent: "Airport rides",
    invalid: "   ",
    invalidText: "Name can't be blank.",
    hint: "1–255 characters.",
    failure: "That name is taken.",
    request: rename,
    answer: detail("Airport rides", ["api.acme.com"]),
    shownAfter: "Airport rides",
  },
  {
    field: "Additional egress domains",
    button: "Save domains",
    busy: "Saving…",
    served: "api.acme.com",
    refetched: "new.acme.com",
    typed: "Turn.Acme.com., api.acme.com,turn.acme.com",
    sent: ["api.acme.com", "turn.acme.com"],
    invalid: "https://api.acme.com",
    invalidText:
      "Enter public hostnames only (e.g. api.example.com), separated by commas.",
    hint: "Comma-separated public hostnames (no scheme or path). Applies to future runs.",
    failure: "The firewall is busy.",
    request: updateDomains,
    answer: detail("Ride booking", ["api.acme.com", "turn.acme.com"]),
    shownAfter: "api.acme.com, turn.acme.com",
  },
];

beforeEach(() => {
  rename.mockReset();
  updateDomains.mockReset();
});

describe.each(FIELDS)("Settings: $field", (one) => {
  const box = () => screen.getByRole("textbox", { name: one.field });
  const button = () => screen.getByRole("button", { name: one.button });
  const type = async (
    user: ReturnType<typeof userEvent.setup>,
    text: string,
  ) => {
    await user.clear(box());
    await user.type(box(), text);
  };

  it("follows the server until it is edited, then keeps what was typed", async () => {
    const { user, refetch } = renderPanel();
    expect(box()).toHaveValue(one.served);
    await refetch(one.refetched, [one.refetched]);
    expect(box()).toHaveValue(one.refetched);
    expect(button()).toBeDisabled();

    await type(user, one.typed);
    await refetch(one.served, [one.served]);
    expect(box()).toHaveValue(one.typed);
    expect(button()).toBeEnabled();
  });

  it("sends the cleaned value once, then follows the server again", async () => {
    let answer: (value: object) => void = () => {};
    one.request.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { user, refetch } = renderPanel();
    await type(user, one.typed);
    await user.click(button());
    expect(
      await screen.findByRole("button", { name: one.busy }),
    ).toBeDisabled();
    expect(one.request.mock.calls).toEqual([["env-1", one.sent]]);

    await act(async () => answer(one.answer));
    await waitFor(() => expect(box()).toHaveValue(one.shownAfter));
    expect(button()).toBeDisabled();
    await refetch(one.refetched, [one.refetched]);
    expect(box()).toHaveValue(one.refetched);
  });

  it("refuses an invalid value without a request, and drops the message on the next edit", async () => {
    const { user, refetch } = renderPanel();
    expect(screen.getByText(one.hint)).toBeInTheDocument();
    await type(user, one.invalid);
    expect(screen.getByText(one.hint)).toBeInTheDocument();
    await user.click(button());
    expect(await screen.findByText(one.invalidText)).toBeInTheDocument();
    expect(box()).not.toHaveFocus();
    await refetch(one.refetched, [one.refetched]);
    expect(screen.getByText(one.invalidText)).toBeInTheDocument();

    await user.type(box(), "/");
    expect(screen.queryByText(one.invalidText)).toBeNull();
    expect(screen.getByText(one.hint)).toBeInTheDocument();
    expect(one.request).not.toHaveBeenCalled();
  });

  it("keeps the typed value and says why when the save fails", async () => {
    one.request.mockRejectedValue(new Error(one.failure));
    const { user } = renderPanel();
    await type(user, one.typed);
    await user.click(button());
    expect(await screen.findByText(one.failure)).toBeInTheDocument();
    expect(box()).toHaveValue(one.typed);
    expect(button()).toBeEnabled();

    await user.type(box(), "x");
    expect(screen.queryByText(one.failure)).toBeNull();
  });

  it("does nothing on Enter", async () => {
    const { user } = renderPanel();
    await type(user, one.typed);
    await user.keyboard("{Enter}");
    expect(one.request).not.toHaveBeenCalled();
  });
});
