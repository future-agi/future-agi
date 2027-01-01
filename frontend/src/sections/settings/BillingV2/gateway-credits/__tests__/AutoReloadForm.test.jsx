import React from "react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import AutoReloadForm from "../AutoReloadForm";

const save = vi.hoisted(() => ({ mutate: vi.fn(), isPending: false }));
vi.mock("../api", () => ({
  useSaveCreditSettings: () => save,
  useSummaryInStep: () => {},
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// What cloud billing answers: the card and the daily limits of the next save.
// It is asked only where auto-reload can be turned on.
const reload = vi.hoisted(() => ({ data: null, isError: false }));
vi.mock("../../reloadSettings", async (importOriginal) => ({
  ...(await importOriginal()),
  useReloadSettings: ({ enabled }) => (enabled ? reload : {}),
}));
const CARD = { id: "pm_unit_4242", brand: "visa", last4: "4242" };
const RELOAD = {
  enabled: true,
  idle_reason: null,
  reload_payment_method: CARD,
  next_payment_method: CARD,
  next_daily_count_cap: 3,
  next_daily_amount_cap_usd: null,
};

beforeEach(() => {
  // Returning the mock would register it as a Vitest cleanup callback.
  save.mutate.mockReset();
  Object.assign(reload, { data: RELOAD, isError: false });
});

const SUMMARY = {
  enabled: true,
  low_balance_threshold_usd: "5.00",
  min_topup_usd: "25.00",
  auto_reload: { enabled: false, threshold_usd: null, amount_usd: null },
};

// The heading names only the controls the form shows.
describe("AutoReloadForm heading", () => {
  it("renders no wallet settings for a self-hosted disabled organization without cloud billing", () => {
    const { container } = render(
      <AutoReloadForm
        summary={{
          ...SUMMARY,
          enabled: false,
          billing_available: false,
          auto_reload: { enabled: false, disabled_reason: "card_declined" },
        }}
        canBuy={false}
      />,
    );
    expect(container).toBeEmptyDOMElement();
    expect(screen.queryByText(/Turn it on again/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("renders low balance and auto-reload settings for a Cloud org even when managed models are off", () => {
    render(
      <AutoReloadForm
        summary={{
          ...SUMMARY,
          enabled: false,
          wallet_enabled: true,
          billing_available: true,
          auto_reload: {
            enabled: false,
            threshold_usd: null,
            amount_usd: null,
          },
        }}
        canBuy
      />,
    );
    expect(
      screen.getByRole("region", { name: "Low balance and auto-reload" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });
  it("without canBuy the heading does not mention auto-reload", () => {
    render(<AutoReloadForm summary={SUMMARY} canBuy={false} />);
    expect(
      screen.getByRole("region", { name: "Low balance alert" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/auto-reload/i)).not.toBeInTheDocument();
  });

  it("with canBuy the heading names the auto-reload switch it shows", () => {
    render(<AutoReloadForm summary={SUMMARY} canBuy />);
    expect(
      screen.getByRole("region", { name: "Low balance and auto-reload" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Auto-reload" }),
    ).toBeInTheDocument();
  });

  it("without canBuy, a server-side turn-off is stated, with no switch to turn back on", () => {
    render(
      <AutoReloadForm
        summary={{
          ...SUMMARY,
          auto_reload: { enabled: false, disabled_reason: "card_declined" },
        }}
        canBuy={false}
      />,
    );
    expect(
      screen.getByText(
        "Automatic reload was turned off because your card was declined.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/turn it on again/i)).not.toBeInTheDocument();
  });
});

const ENABLED = {
  ...SUMMARY,
  auto_reload: {
    enabled: true,
    threshold_usd: "5.00",
    amount_usd: "30.00",
    disabled_reason: "",
  },
};
// The copy is written out here, not imported, so a change to what the person
// agrees to is a deliberate change to these tests.
const TERMS =
  "I authorize Future AGI to charge my saved payment method for the selected auto-reload amount whenever my credit balance is at or below the selected threshold, subject to configured limits. These charges may occur without me being present. I can stop future auto-reloads by disabling auto-reload in my credit settings; a payment already initiated may still complete.";
const CHARGE =
  "Future AGI will charge $30.00 to your card ending in 4242 whenever your credit balance is at or below $5.00. At most 3 reloads and $90.00 a day.";
// Where nothing can be agreed to, no card is read.
const CHARGE_WITHOUT_CARD =
  "Future AGI will charge $30.00 to your saved payment method whenever your credit balance is at or below $5.00.";
const AGREE = "I agree to the auto-reload authorization above";
const NOT_AGREED =
  "Agree to the auto-reload authorization before saving with auto-reload on.";
const ENABLED_BODY = {
  low_balance_threshold_usd: 5,
  auto_reload: {
    enabled: true,
    consent_version: "auto-reload-v1",
    payment_method_id: "pm_unit_4242",
    threshold_usd: 5,
    amount_usd: 30,
  },
};

const agreement = () => screen.getByRole("checkbox", { name: AGREE });
const saveButton = () => screen.getByRole("button", { name: "Save" });
const autoReload = () => screen.getByRole("checkbox", { name: "Auto-reload" });

it("says why a reload that is on adds nothing, and what helps", () => {
  reload.data = { ...RELOAD, idle_reason: "consent_actor_not_admin" };
  render(
    <AutoReloadForm
      summary={{
        ...ENABLED,
        auto_reload: {
          ...ENABLED.auto_reload,
          disabled_reason: "consent_actor_not_admin",
        },
      }}
      canBuy
    />,
  );
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Automatic reload is on but adds nothing because the person who agreed to it is no longer an owner or admin. Accept the authorization below and save.",
  );
  expect(screen.queryByText(/turned off/)).not.toBeInTheDocument();
});

// The server refuses every save with auto-reload on unless the person agreed
// to the current terms for that save; turning it off needs no agreement.
describe("AutoReloadForm authorization", () => {
  it("with auto-reload on, the versioned terms and the chosen charge are shown before saving", () => {
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    const region = screen.getByRole("region", {
      name: "Low balance and auto-reload",
    });
    expect(
      within(region).getByText("Auto-reload authorization"),
    ).toBeInTheDocument();
    expect(
      within(region).getByText("Terms version auto-reload-v1"),
    ).toBeInTheDocument();
    expect(within(region).getByText(TERMS)).toBeInTheDocument();
    expect(within(region).getByText(CHARGE)).toBeInTheDocument();
    expect(
      within(region).getByRole("checkbox", { name: AGREE }),
    ).not.toBeChecked();
    expect(
      within(region).getAllByRole("checkbox", { name: "Auto-reload" }),
    ).toHaveLength(1);
    expect(screen.queryAllByRole("alert")).toHaveLength(0);
  });

  it("an enabled save without agreement is refused locally", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(NOT_AGREED);
    expect(save.mutate).not.toHaveBeenCalled();
  });

  it("after agreement the save sends consent_version and numeric values", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(agreement());
    expect(agreement()).toBeChecked();
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    expect(save.mutate.mock.calls[0][0]).toEqual(ENABLED_BODY);
  });

  it("changing the threshold or amount after agreeing clears the agreement", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(agreement());
    const amount = screen.getByLabelText("Reload amount (USD)");
    await user.clear(amount);
    await user.type(amount, "40");
    expect(agreement()).not.toBeChecked();
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(NOT_AGREED);
    expect(save.mutate).not.toHaveBeenCalled();

    await user.click(agreement());
    const threshold = screen.getByLabelText(
      "Reload when balance is at or below (USD)",
    );
    await user.clear(threshold);
    await user.type(threshold, "6");
    expect(agreement()).not.toBeChecked();
    await user.click(saveButton());
    expect(save.mutate).not.toHaveBeenCalled();
  });

  it("turning auto-reload off and on again needs a new agreement", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(agreement());
    await user.click(autoReload());
    await user.click(autoReload());
    expect(autoReload()).toBeChecked();
    expect(agreement()).not.toBeChecked();
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(NOT_AGREED);
    expect(save.mutate).not.toHaveBeenCalled();
  });

  it("a low-balance-only change while auto-reload is on still needs agreement", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    const lowBalance = screen.getByLabelText(
      "Alert when balance falls below (USD)",
    );
    await user.clear(lowBalance);
    await user.type(lowBalance, "7");
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(NOT_AGREED);
    expect(save.mutate).not.toHaveBeenCalled();

    await user.click(agreement());
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    expect(save.mutate.mock.calls[0][0]).toEqual({
      ...ENABLED_BODY,
      low_balance_threshold_usd: 7,
    });
  });

  it("the agreement clears after every settled save", async () => {
    const user = userEvent.setup();
    save.mutate.mockImplementation((_body, options) => options.onSuccess());
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(agreement());
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    expect(agreement()).not.toBeChecked();

    save.mutate.mockImplementation((_body, options) =>
      options.onError({
        code: "billing_unavailable",
        result: "The managed credit operation could not be completed.",
        statusCode: 503,
      }),
    );
    await user.click(agreement());
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("alert").textContent).toBe(
      "The managed credit operation could not be completed.",
    );
    expect(agreement()).not.toBeChecked();
  });

  it("an outdated-terms refusal says so plainly with reload guidance", async () => {
    const user = userEvent.setup();
    save.mutate.mockImplementation((_body, options) =>
      options.onError({
        status: false,
        code: "auto_reload_consent_outdated",
        message:
          "Auto-reload terms changed. Review and acknowledge the current version.",
        result:
          "Auto-reload terms changed. Review and acknowledge the current version.",
        statusCode: 400,
      }),
    );
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(agreement());
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(
      "Auto-reload terms changed. Review and acknowledge the current version. Reload this page to see the current terms.",
    );
    expect(agreement()).not.toBeChecked();
  });

  it("turning auto-reload off saves without consent or agreement", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.click(autoReload());
    expect(screen.queryByRole("checkbox", { name: AGREE })).toBeNull();
    expect(screen.queryByText("Auto-reload authorization")).toBeNull();
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    const body = save.mutate.mock.calls[0][0];
    expect(body).toEqual({
      low_balance_threshold_usd: 5,
      auto_reload: { enabled: false, threshold_usd: null, amount_usd: null },
    });
    expect(body.auto_reload).not.toHaveProperty("consent_version");
  });

  it("server-enabled auto-reload can be revoked without agreement where purchases are unavailable", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ENABLED} canBuy={false} />);
    const region = screen.getByRole("region", {
      name: "Low balance and auto-reload",
    });
    expect(within(region).getByText(TERMS)).toBeInTheDocument();
    expect(within(region).getByText(CHARGE_WITHOUT_CARD)).toBeInTheDocument();
    expect(agreement()).toBeDisabled();
    await user.click(autoReload());
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    expect(save.mutate.mock.calls[0][0]).toEqual({
      low_balance_threshold_usd: 5,
      auto_reload: { enabled: false, threshold_usd: null, amount_usd: null },
    });
  });

  it("the agreement cannot be given until both values are set", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={SUMMARY} canBuy />);
    await user.click(autoReload());
    expect(
      screen.getByText(
        "Set the reload threshold and amount to see the charge you authorize.",
      ),
    ).toBeInTheDocument();
    expect(agreement()).toBeDisabled();
    await user.type(
      screen.getByLabelText("Reload when balance is at or below (USD)"),
      "5",
    );
    expect(agreement()).toBeDisabled();
    await user.type(screen.getByLabelText("Reload amount (USD)"), "30");
    expect(agreement()).toBeEnabled();
    expect(screen.getByText(CHARGE)).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Set the reload threshold and amount to see the charge you authorize.",
      ),
    ).toBeNull();
  });
});

// A person agrees to one card and to daily limits, so both are named before.
describe("AutoReloadForm and the card it agrees to", () => {
  const OTHER = { id: "pm_unit_5555", brand: "visa", last4: "5555" };
  const MOVED =
    "Auto-reload now charges another card ending in 4242. Saving moves it to your default card ending in 5555.";

  it("says when saving moves a running reload to another card, and names that card in the save", async () => {
    const user = userEvent.setup();
    reload.data = { ...RELOAD, next_payment_method: OTHER };
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(screen.getByText(MOVED)).toBeInTheDocument();
    expect(
      screen.getByText(/to your card ending in 5555 whenever/),
    ).toBeInTheDocument();
    await user.click(agreement());
    await user.click(saveButton());
    expect(
      save.mutate.mock.calls[0][0].auto_reload.payment_method_id,
    ).toBe("pm_unit_5555");
  });

  it("asks again when the card changes after the agreement", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(screen.queryByText(/moves it to your default card/)).toBeNull();
    await user.click(agreement());
    expect(agreement()).toBeChecked();
    reload.data = { ...RELOAD, next_payment_method: OTHER };
    rerender(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(agreement()).not.toBeChecked();
    await user.click(saveButton());
    expect(save.mutate).not.toHaveBeenCalled();
  });

  it.each([
    ["40.1", "$120.30"],
    ["25.10", "$75.30"],
    ["33.35", "$100.05"],
  ])("counts the daily limit for %s in whole cents", (amount, limit) => {
    const auto_reload = { ...ENABLED.auto_reload, amount_usd: amount };
    render(<AutoReloadForm summary={{ ...ENABLED, auto_reload }} canBuy />);
    expect(screen.getByText(/At most 3 reloads/)).toHaveTextContent(
      `At most 3 reloads and ${limit} a day.`,
    );
  });

  it("names a daily limit that does not follow the amount", () => {
    reload.data = {
      ...RELOAD,
      next_daily_count_cap: 1,
      next_daily_amount_cap_usd: 40,
    };
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(
      screen.getByText(/At most 1 reload and \$40\.00 a day\./),
    ).toBeInTheDocument();
  });

  it.each([
    ["no card is saved", { data: { ...RELOAD, enabled: false, next_payment_method: null } }, /add a card or make a saved one the default/],
    ["the card cannot be read", { data: undefined, isError: true }, /could not be read/],
    ["billing cannot say which cards are saved", { data: { ...RELOAD, payment_method_unread: true, next_payment_method: null } }, /could not be read/],
    ["the card is still being read", { data: undefined }, /^Reading your saved card/],
  ])("offers no agreement while %s, but reload can be turned off", async (_when, answer, words) => {
    const user = userEvent.setup();
    Object.assign(reload, answer);
    render(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(screen.getByRole("status")).toHaveTextContent(words);
    expect(agreement()).toBeDisabled();
    await user.click(saveButton());
    expect(save.mutate).not.toHaveBeenCalled();
    await user.click(autoReload());
    await user.click(saveButton());
    expect(save.mutate.mock.calls[0][0].auto_reload.enabled).toBe(false);
  });

  it.each([
    ["another card is left", CARD, /Turn it on again to use your default card/],
    ["no card is left", null, /Choose a default card or add one, then/],
  ])(
    "says that the card was removed, which only cloud billing knows: %s",
    (_when, left, advice) => {
      reload.data = {
        ...RELOAD,
        enabled: false,
        last_failure_reason: "payment_method_removed",
        reload_payment_method: null,
        next_payment_method: left,
      };
      render(<AutoReloadForm summary={ENABLED} canBuy />);
      const notice = screen.getByText(
        /turned off because the card it charged was removed/,
      );
      expect(notice).toHaveTextContent(advice);
      // The summary still says on. The switch must not contradict the notice.
      expect(autoReload()).not.toBeChecked();
    },
  );

  it("says that an earlier reload is on and that saving here ends it", () => {
    const EARLIER = /set up earlier is still on\. Saving this form ends it/;
    reload.data = { ...RELOAD, reload_payment_method: null };
    const { rerender } = render(<AutoReloadForm summary={SUMMARY} canBuy />);
    expect(autoReload()).not.toBeChecked();
    expect(screen.getByText(EARLIER)).toBeInTheDocument();

    // The reload of this form: agreed to for a card, or on in the summary.
    reload.data = RELOAD;
    rerender(<AutoReloadForm summary={{ ...SUMMARY }} canBuy />);
    expect(screen.queryByText(EARLIER)).toBeNull();
    reload.data = { ...RELOAD, reload_payment_method: null };
    rerender(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(screen.queryByText(EARLIER)).toBeNull();
  });

  it("gives no reason of an earlier reload beside a switch that is off", () => {
    reload.data = { ...RELOAD, idle_reason: "auto_reload_consent_required" };
    const { rerender } = render(<AutoReloadForm summary={SUMMARY} canBuy />);
    expect(autoReload()).not.toBeChecked();
    expect(screen.queryByText(/Automatic reload is on/)).toBeNull();
    rerender(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(screen.getByText(/Automatic reload is on/)).toBeInTheDocument();
  });

  it("keeps what somebody types when the removed card becomes known", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<AutoReloadForm summary={ENABLED} canBuy />);
    await user.clear(screen.getByLabelText("Reload amount (USD)"));
    await user.type(screen.getByLabelText("Reload amount (USD)"), "45");
    reload.data = {
      ...RELOAD,
      enabled: false,
      last_failure_reason: "payment_method_removed",
      reload_payment_method: null,
    };
    rerender(<AutoReloadForm summary={ENABLED} canBuy />);
    expect(autoReload()).not.toBeChecked();
    await user.click(autoReload());
    expect(screen.getByLabelText("Reload amount (USD)")).toHaveValue(45);
  });
});

// This release runs no automatic reload, and the server says so for every
// organization: disabled_reason "auto_reload_unavailable".
const UNAVAILABLE = "Automatic reloads are not available in this release.";
const NOT_RUNNING = `Auto-reload is on in your settings but is not running. ${UNAVAILABLE}`;
const TURN_OFF_TO_SAVE = `${UNAVAILABLE} Turn off auto-reload to save your other settings.`;
const OFF_UNAVAILABLE = {
  ...SUMMARY,
  auto_reload: {
    ...SUMMARY.auto_reload,
    disabled_reason: "auto_reload_unavailable",
  },
};
const ON_UNAVAILABLE = {
  ...ENABLED,
  auto_reload: {
    ...ENABLED.auto_reload,
    disabled_reason: "auto_reload_unavailable",
  },
};

describe("AutoReloadForm when automatic reloads are not available", () => {
  it.each([
    ["where credit can be bought", true],
    ["where credit cannot be bought", false],
  ])(
    "keeps the switch visible and disabled with the sentence beside it, %s",
    (_where, canBuy) => {
      render(<AutoReloadForm summary={OFF_UNAVAILABLE} canBuy={canBuy} />);
      const region = screen.getByRole("region", {
        name: "Low balance and auto-reload",
      });
      const control = within(region).getByRole("checkbox", {
        name: "Auto-reload",
      });
      expect(control).toBeDisabled();
      expect(control).not.toBeChecked();
      expect(control).toHaveAccessibleDescription(UNAVAILABLE);
      expect(within(region).getByText(UNAVAILABLE)).toBeInTheDocument();
      expect(screen.queryByText(/will charge/i)).toBeNull();
      expect(screen.queryByText(/payment method|card/i)).toBeNull();
      expect(screen.queryByText(/auto_reload_unavailable/)).toBeNull();
      expect(screen.queryByText(/was turned off/i)).toBeNull();
      expect(screen.queryByRole("checkbox", { name: AGREE })).toBeNull();
    },
  );

  it("an organization whose saved setting is on is told it is not running, and offered no agreement", () => {
    render(<AutoReloadForm summary={ON_UNAVAILABLE} canBuy />);
    const region = screen.getByRole("region", {
      name: "Low balance and auto-reload",
    });
    const control = within(region).getByRole("checkbox", {
      name: "Auto-reload",
    });
    expect(control).toBeChecked();
    expect(control).toHaveAccessibleDescription(NOT_RUNNING);
    expect(within(region).getByText(NOT_RUNNING)).toBeInTheDocument();
    expect(screen.queryByText(CHARGE)).toBeNull();
    expect(screen.queryByText(TERMS)).toBeNull();
    expect(screen.queryByText("Auto-reload authorization")).toBeNull();
    expect(screen.queryByRole("checkbox", { name: AGREE })).toBeNull();
    expect(screen.queryByText(/payment method|card/i)).toBeNull();
    expect(screen.queryByText(/auto_reload_unavailable/)).toBeNull();
  });

  it("a saved-on setting can still be turned off, not back on, and saved without agreement", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ON_UNAVAILABLE} canBuy />);
    await user.click(autoReload());
    expect(autoReload()).not.toBeChecked();
    expect(autoReload()).toBeDisabled();
    await user.click(saveButton());
    expect(save.mutate).toHaveBeenCalledTimes(1);
    const body = save.mutate.mock.calls[0][0];
    expect(body).toEqual({
      low_balance_threshold_usd: 5,
      auto_reload: { enabled: false, threshold_usd: null, amount_usd: null },
    });
    expect(body.auto_reload).not.toHaveProperty("consent_version");
  });

  it("saving while the saved-on setting is still on is refused here with the sentence", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={ON_UNAVAILABLE} canBuy />);
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(TURN_OFF_TO_SAVE);
    expect(save.mutate).not.toHaveBeenCalled();
  });
});

describe("AutoReloadForm low-balance email", () => {
  const OFF_RELOAD = {
    enabled: false,
    threshold_usd: null,
    amount_usd: null,
  };
  const DEFAULT = {
    ...SUMMARY,
    low_balance_threshold_usd: null,
    low_balance_alert_enabled: true,
    low_balance_default_usd: "10.00",
  };
  const OFF = { ...DEFAULT, low_balance_alert_enabled: false };
  const radio = (name) => screen.getByRole("radio", { name });
  const LEVEL = "Alert when balance falls below (USD)";

  it("shows the default level in dollars and saves it as the default", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={DEFAULT} canBuy />);
    expect(radio("Default: below $10.00")).toBeChecked();
    expect(radio("Default: below $10.00")).toHaveAccessibleDescription(
      /^20% of your last top-up/,
    );
    expect(screen.queryByLabelText(LEVEL)).toBeNull();
    await user.click(saveButton());
    expect(save.mutate.mock.calls[0][0]).toEqual({
      low_balance_threshold_usd: null,
      low_balance_alert_enabled: true,
      auto_reload: OFF_RELOAD,
    });
  });

  it("says when the default starts before the first credit", () => {
    render(
      <AutoReloadForm
        summary={{ ...DEFAULT, low_balance_default_usd: null }}
        canBuy
      />,
    );
    expect(radio("Default: starts with your first credit")).toBeChecked();
  });

  it("shows an own level and changes it to off", async () => {
    const user = userEvent.setup();
    render(
      <AutoReloadForm
        summary={{ ...DEFAULT, low_balance_threshold_usd: "7.00" }}
        canBuy
      />,
    );
    expect(radio("Your own level")).toBeChecked();
    expect(screen.getByLabelText(LEVEL)).toHaveValue(7);
    await user.click(radio("Off"));
    expect(screen.queryByLabelText(LEVEL)).toBeNull();
    await user.click(saveButton());
    expect(save.mutate.mock.calls[0][0]).toEqual({
      low_balance_threshold_usd: null,
      low_balance_alert_enabled: false,
      auto_reload: OFF_RELOAD,
    });
  });

  it("shows off, and refuses an own level that is empty", async () => {
    const user = userEvent.setup();
    render(<AutoReloadForm summary={OFF} canBuy />);
    expect(radio("Off")).toBeChecked();
    await user.click(radio("Your own level"));
    await user.click(saveButton());
    expect(screen.getByRole("alert").textContent).toBe(
      "Enter your own alert level, or choose another option.",
    );
    expect(save.mutate).not.toHaveBeenCalled();
    await user.type(screen.getByLabelText(LEVEL), "12.5");
    await user.click(saveButton());
    expect(save.mutate.mock.calls[0][0]).toEqual({
      low_balance_threshold_usd: 12.5,
      auto_reload: OFF_RELOAD,
    });
  });

  it("says when the default sends an email while auto-reload is on", async () => {
    const user = userEvent.setup();
    render(
      <AutoReloadForm
        summary={{ ...DEFAULT, auto_reload: ENABLED.auto_reload }}
        canBuy
      />,
    );
    const paused =
      /With auto-reload on, this email is sent only if the reload doesn't come in time\./;
    expect(screen.getByText(paused)).toBeInTheDocument();
    await user.click(autoReload());
    expect(screen.queryByText(paused)).toBeNull();
  });
});

describe("AutoReloadForm limits", () => {
  const LIMITS = {
    min_threshold_usd: 5,
    max_threshold_usd: 1000,
    max_amount_usd: 2000,
  };
  const enter = async (user, label, value) => {
    await user.clear(screen.getByLabelText(label));
    await user.type(screen.getByLabelText(label), value);
  };

  it("names them beside the fields", () => {
    reload.data = { ...RELOAD, ...LIMITS };
    render(<AutoReloadForm summary={ENABLED} canBuy />);

    expect(
      screen.getByText("At least $5.00, at most $1,000.00."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("At least $25.00, at most $2,000.00."),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "Reload amount (USD)",
      "2000.01",
      "The reload amount must be at most $2,000.00.",
    ],
    ["Reload amount (USD)", "24", "The reload amount must be at least $25.00."],
    [
      "Reload amount (USD)",
      "25.999",
      "The reload amount must be in whole cents, such as 25.50.",
    ],
    [
      "Reload when balance is at or below (USD)",
      "1001",
      "The threshold must be at most $1,000.00.",
    ],
    [
      "Reload when balance is at or below (USD)",
      "4",
      "The threshold must be at least $5.00.",
    ],
  ])(
    "%s %s: names no charge, and is not sent",
    async (label, value, message) => {
      const user = userEvent.setup();
      reload.data = { ...RELOAD, ...LIMITS };
      render(<AutoReloadForm summary={ENABLED} canBuy />);
      await enter(user, label, value);

      expect(screen.queryByText(/Future AGI will charge/)).toBeNull();
      expect(agreement()).toBeDisabled();
      await user.click(saveButton());
      expect(screen.getByRole("alert").textContent).toBe(message);
      expect(save.mutate).not.toHaveBeenCalled();
    },
  );
});
