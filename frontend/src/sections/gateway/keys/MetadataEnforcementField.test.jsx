import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  userEvent,
} from "src/utils/test-utils";
import CreateKeyDialog from "./CreateKeyDialog";
import EditKeyDialog from "./EditKeyDialog";
import MetadataEnforcementField from "./MetadataEnforcementField";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));
const properties = vi.hoisted(() => ({ read: {} }));
vi.mock("../custom-properties/hooks/useCustomProperties", () => ({
  useCustomProperties: () => properties.read,
}));

const setting = () =>
  screen.getByRole("combobox", { name: /Request metadata enforcement/ });
const choose = async (name) => {
  await userEvent.click(setting());
  await userEvent.click(screen.getByRole("option", { name }));
};

beforeEach(() => {
  properties.read = {
    data: [
      { name: "application", required: true },
      { name: "service", required: true },
      { name: "optional", required: false },
      { name: "one-project-only", required: true, project: "p1" },
    ],
  };
  http.post.mockReset().mockResolvedValue({ data: { result: {} } });
  http.patch.mockReset().mockResolvedValue({ data: { result: {} } });
});

describe("MetadataEnforcementField", () => {
  it("shows the required properties and allows a staged rollout", () => {
    const onChange = vi.fn();
    render(<MetadataEnforcementField value="off" onChange={onChange} />);
    expect(
      screen.getByText("Required properties: application, service"),
    ).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "Log only" }));
    expect(onChange).toHaveBeenCalledWith("log_only");
  });

  it("does not say none are required while they load", () => {
    properties.read = { isLoading: true };
    render(<MetadataEnforcementField value="off" onChange={vi.fn()} />);
    expect(
      screen.getByRole("status", { name: "Loading required properties" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No required properties/)).toBeNull();
  });

  it("starts Off in a new key and is sent as chosen", async () => {
    render(
      <CreateKeyDialog
        open
        onClose={vi.fn()}
        onCreated={vi.fn()}
        gatewayId="gw"
      />,
    );
    expect(setting()).toHaveTextContent("Off");
    await choose("Reject invalid requests");
    await userEvent.type(screen.getByRole("textbox", { name: /Name/ }), "CI");
    await userEvent.click(screen.getByRole("button", { name: "Create key" }));
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(http.post.mock.calls[0][1]).toMatchObject({
      metadata_enforcement: "reject",
    });
  });

  it("starts from the saved value in an existing key and is sent as chosen", async () => {
    render(
      <EditKeyDialog
        open
        onClose={vi.fn()}
        gatewayId="gw"
        keyData={{ id: "k1", name: "CI", metadataEnforcement: "log_only" }}
      />,
    );
    expect(setting()).toHaveTextContent("Log only");
    await choose("Off");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(http.patch).toHaveBeenCalledTimes(1));
    expect(http.patch.mock.calls[0][1]).toMatchObject({
      metadata_enforcement: "off",
    });
  });
});
