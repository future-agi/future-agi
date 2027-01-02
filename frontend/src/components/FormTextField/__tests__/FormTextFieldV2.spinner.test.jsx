import { useEffect } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SnackbarProvider } from "notistack";
import { useForm } from "react-hook-form";
import { afterEach, describe, expect, it, vi } from "vitest";
import bundled from "src/components/iconify/offline-icons.json";
import { registerOfflineIcon } from "src/components/iconify/registry";
import AlertSettingsForm from "src/sections/projects/Alerts/components/AlertSettingsForm";
import { AlertConfigValidationSchema } from "src/sections/projects/Alerts/components/validation";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "src/sections/projects/Alerts/store/useAlertSheetStore";
import {
  resetAlertStoreState,
  useAlertStore,
} from "src/sections/projects/Alerts/store/useAlertStore";
import axios from "src/utils/axios";
import { renderWithRouter } from "src/utils/test-utils";
import FormTextFieldV2 from "../FormTextFieldV2";

for (const icon of [
  "solar:alt-arrow-up-linear",
  "solar:alt-arrow-down-linear",
]) {
  registerOfflineIcon(icon, bundled[icon]);
}

const WARNING = "warning_threshold_value";
const CRITICAL = "critical_threshold_value";

function renderPair({
  operator = "greater_than",
  warning = "",
  critical = 5,
  withHandler = true,
} = {}) {
  const update = vi.fn();
  const notify = vi.fn();
  const blur = vi.fn();

  function Thresholds() {
    const { control, getValues, subscribe, trigger } = useForm({
      mode: "onChange",
      resolver: zodResolver(AlertConfigValidationSchema),
      defaultValues: {
        name: "Response time",
        metric_type: "span_response_time",
        alert_frequency: 60,
        threshold_type: "static",
        threshold_operator: operator,
        [WARNING]: warning,
        [CRITICAL]: critical,
        notification: { method: "email", emails: ["alerts@example.test"] },
      },
    });

    useEffect(
      () =>
        subscribe({
          formState: { values: true },
          callback: ({ name, type, values }) => {
            if (type === "change") update(name, values[name]);
          },
        }),
      [subscribe],
    );

    // As in the alert form, revalidate both paths after either field changes.
    const handleChange = (name) => (event) => {
      notify(name, event.target.value, getValues(name), event);
      void trigger([CRITICAL, WARNING]);
    };

    return (
      <>
        {[WARNING, CRITICAL].map((name) => (
          <FormTextFieldV2
            key={name}
            control={control}
            fieldName={name}
            fieldType="number"
            label={name === WARNING ? "Warning" : "Critical"}
            onChange={withHandler ? handleChange(name) : undefined}
            onBlur={blur}
          />
        ))}
      </>
    );
  }

  render(<Thresholds />);
  return {
    user: userEvent.setup(),
    update,
    notify,
    blur,
    [WARNING]: screen.getByRole("spinbutton", { name: "Warning" }),
    [CRITICAL]: screen.getByRole("spinbutton", { name: "Critical" }),
  };
}

// The real spinner renders the up and down icons in that order.
function arrow(input, direction) {
  const [up, down] = input.parentElement.querySelectorAll("svg");
  return direction === "up" ? up : down;
}

async function expectPairInvalid(pair, invalid) {
  await waitFor(() => {
    for (const name of [WARNING, CRITICAL]) {
      expect(pair[name]).toHaveAttribute("aria-invalid", String(invalid));
    }
  });
}

async function enterInvalidPair(pair, warning = "5") {
  fireEvent.change(pair[WARNING], { target: { value: warning } });
  await expectPairInvalid(pair, true);
  pair.update.mockClear();
  pair.notify.mockClear();
}

describe("FormTextFieldV2 numeric spinner", () => {
  it.each([
    ["greater_than", CRITICAL, "up", 6],
    ["greater_than", WARNING, "down", 4],
    ["less_than", CRITICAL, "down", 4],
    ["less_than", WARNING, "up", 6],
  ])(
    "clears both errors for %s after stepping %s %s",
    async (operator, name, direction, next) => {
      const pair = renderPair({ operator });
      await enterInvalidPair(pair);
      const input = pair[name];
      await pair.user.click(input);
      await pair.user.click(arrow(input, direction));

      expect(pair.update).toHaveBeenCalledTimes(1);
      expect(pair.update).toHaveBeenCalledWith(name, next);
      expect(pair.notify).toHaveBeenCalledTimes(1);
      const target = expect.objectContaining({
        name,
        type: "number",
        value: String(next),
        valueAsNumber: next,
      });
      expect(pair.notify).toHaveBeenCalledWith(
        name,
        String(next),
        next,
        expect.objectContaining({
          type: "change",
          target,
          currentTarget: target,
        }),
      );
      await expectPairInvalid(pair, false);
      expect(input).toHaveValue(next);
      expect(input).toHaveFocus();
      expect(pair.blur).not.toHaveBeenCalled();
    },
  );

  it("keeps both errors until the pair is strictly ordered", async () => {
    const pair = renderPair();
    await enterInvalidPair(pair, "6");
    await pair.user.click(arrow(pair[CRITICAL], "up"));
    expect(pair[CRITICAL]).toHaveValue(6);
    await expectPairInvalid(pair, true);

    await pair.user.click(arrow(pair[CRITICAL], "up"));
    await expectPairInvalid(pair, false);
    expect(pair.notify).toHaveBeenCalledTimes(2);
    expect(pair.update.mock.calls).toEqual([
      [CRITICAL, 6],
      [CRITICAL, 7],
    ]);
  });

  it.each([
    [1, "down"],
    // At this magnitude adding one yields the same number.
    [2 ** 53, "up"],
  ])(
    "does not update or notify when %s cannot step %s",
    async (critical, direction) => {
      const pair = renderPair({ critical });
      const input = pair[CRITICAL];
      await pair.user.click(input);
      await pair.user.click(arrow(input, direction));
      expect(input).toHaveValue(critical);
      expect(input).toHaveFocus();
      expect(pair.update).not.toHaveBeenCalled();
      expect(pair.notify).not.toHaveBeenCalled();
    },
  );

  it("keeps the original input event when typing a decimal", async () => {
    const pair = renderPair();
    await enterInvalidPair(pair);
    const input = pair[CRITICAL];
    fireEvent.change(input, { target: { value: "6.25" } });
    await expectPairInvalid(pair, false);
    expect(pair.update.mock.calls).toEqual([[CRITICAL, 6.25]]);
    expect(pair.notify).toHaveBeenCalledTimes(1);
    expect(pair.notify).toHaveBeenCalledWith(
      CRITICAL,
      "6.25",
      6.25,
      expect.objectContaining({ target: input }),
    );
  });

  it("clears both errors when the optional warning is erased", async () => {
    const pair = renderPair();
    await enterInvalidPair(pair);
    await pair.user.clear(pair[WARNING]);
    await expectPairInvalid(pair, false);
    expect(pair[WARNING]).toHaveValue(null);
    expect(pair.update.mock.calls).toEqual([[WARNING, ""]]);
    expect(pair.notify).toHaveBeenCalledTimes(1);
    expect(pair.notify).toHaveBeenCalledWith(
      WARNING,
      "",
      "",
      expect.anything(),
    );
  });

  it("still steps a field with no external change handler", async () => {
    const pair = renderPair({ withHandler: false, critical: 5.5 });
    const input = pair[CRITICAL];
    await pair.user.click(input);
    await pair.user.click(arrow(input, "up"));
    expect(input).toHaveValue(6);
    await pair.user.click(arrow(input, "down"));
    expect(input).toHaveValue(5);
    expect(pair.update.mock.calls).toEqual([
      [CRITICAL, 6],
      [CRITICAL, 5],
    ]);
    expect(input).toHaveFocus();
    expect(pair.blur).not.toHaveBeenCalled();
  });
});

describe("Alert threshold preview", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("resumes the debounced preview with one click and no blur", async () => {
    const user = userEvent.setup();
    const preview = vi.fn();
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    useAlertStore.setState({
      openSheetView: "alert-1",
      selectedProject: "project-1",
      alertType: "count_of_errors",
    });
    useAlertSheetStore.setState({
      alertRuleDetails: {
        id: "alert-1",
        name: "Error count",
        metric_type: "count_of_errors",
        alert_frequency: 60,
        threshold_type: "static",
        threshold_operator: "greater_than",
        [WARNING]: 4,
        [CRITICAL]: 5,
        notification_emails: ["alerts@example.test"],
      },
      gridRef: { current: null },
    });

    const { container } = renderWithRouter(
      <SnackbarProvider>
        <AlertSettingsForm
          onThresholdTypeChange={vi.fn()}
          setThresholdOperator={vi.fn()}
          setWarningValue={vi.fn()}
          setCriticalValue={vi.fn()}
          setFormIsDirty={vi.fn()}
          onPayloadChange={preview}
        />
      </SnackbarProvider>,
    );
    const pair = {
      [WARNING]: container.querySelector(
        '[data-alert-field="warning-threshold-value"]',
      ),
      [CRITICAL]: container.querySelector(
        '[data-alert-field="critical-threshold-value"]',
      ),
    };
    const expectPreview = (critical, enabled) =>
      waitFor(
        () =>
          expect(preview).toHaveBeenLastCalledWith(
            expect.objectContaining({ [WARNING]: 5, [CRITICAL]: critical }),
            enabled,
            false,
          ),
        { timeout: 3000 },
      );

    fireEvent.change(pair[WARNING], { target: { value: "5" } });
    await expectPairInvalid(pair, true);
    await expectPreview(5, false);

    await user.click(pair[CRITICAL]);
    await user.click(arrow(pair[CRITICAL], "up"));
    await expectPairInvalid(pair, false);
    await expectPreview(6, true);
    expect(pair[CRITICAL]).toHaveFocus();
  });
});
