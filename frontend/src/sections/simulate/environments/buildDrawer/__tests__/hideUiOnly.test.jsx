import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import UiOnlyFlag from "../../components/UiOnlyFlag";
import { CATALOG_ITEMS } from "../buildDrawerCatalog";
import ConnectSection from "../ConnectSection";
import HostedForm from "../forms/HostedForm";
import LiveKitForm from "../forms/LiveKitForm";
import PhoneForm from "../forms/PhoneForm";

// The flag stays off, as in a customer build; a case flips it to prove the
// same form shows the flow when it is on.
const flag = vi.hoisted(() => ({ show: false }));
vi.mock("../../uiOnlyFeatures", async (original) => ({
  ...(await original()),
  get SHOW_UI_ONLY_FLOWS() {
    return flag.show;
  },
}));

afterEach(() => {
  flag.show = false;
});

const withClient = (ui) => (
  <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
);

describe("Customer builds hide the UI only flows", () => {
  it("keeps the flag off by default", async () => {
    // The real module, not the stand-in above: what a customer build ships.
    const actual = await vi.importActual("../../uiOnlyFeatures");
    expect(actual.SHOW_UI_ONLY_FLOWS).toBe(false);
  });

  it("renders no UI only pill at all", () => {
    render(<UiOnlyFlag feature="deleteRun" />);
    expect(screen.queryByLabelText("UI only")).toBeNull();
    expect(screen.queryByText("UI only")).toBeNull();
  });

  describe("Vapi form", () => {
    const vapi = CATALOG_ITEMS.find((it) => it.id === "vapi");
    const withKey = () => {
      render(withClient(<HostedForm item={vapi} />));
      fireEvent.change(screen.getAllByPlaceholderText("Paste the key")[0], {
        target: { value: "vapi-key" },
      });
    };

    it("offers no Chat chip and no Enable observability row", () => {
      withKey();
      expect(screen.queryByRole("button", { name: /^Chat/ })).toBeNull();
      expect(screen.queryByText("Enable observability")).toBeNull();
      expect(
        screen.queryByRole("checkbox", { name: "Enable observability" }),
      ).toBeNull();
    });

    it("offers both again when the flag is on", () => {
      flag.show = true;
      withKey();
      expect(
        screen.getByRole("button", { name: /^Chat/ }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Enable observability" }),
      ).toBeInTheDocument();
    });
  });

  describe("LiveKit form", () => {
    it("has no room-config control", () => {
      render(withClient(<LiveKitForm />));
      expect(screen.queryByText("Room config and sessions at once")).toBeNull();
    });

    it("has the room-config control when the flag is on", () => {
      flag.show = true;
      render(withClient(<LiveKitForm />));
      expect(
        screen.getByText("Room config and sessions at once"),
      ).toBeInTheDocument();
    });
  });

  it("drops a UI only way from the connect list", () => {
    const items = [
      {
        id: "live-way",
        tab: "other",
        name: "Live way",
        setup: { panel: "phone" },
      },
      {
        id: "sample-way",
        tab: "other",
        name: "Sample way",
        setup: { panel: "endpoint", uiOnly: true },
      },
    ];
    render(<ConnectSection items={items} onPick={vi.fn()} />);
    expect(screen.getByText("Live way")).toBeInTheDocument();
    expect(screen.queryByText("Sample way")).toBeNull();
  });

  it("offers the phone setup inbound and as one prompt only", () => {
    render(withClient(<PhoneForm />));
    expect(screen.queryByRole("button", { name: /Outbound/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Steps/ })).toBeNull();
    expect(screen.queryByLabelText("UI only")).toBeNull();
  });
});
