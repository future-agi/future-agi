import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import SecurityConfigTab from "./SecurityConfigTab";
import {
  GATEWAY_CONFIG_QUERY_KEY,
  useGatewayConfig,
} from "../providers/hooks/useGatewayConfig";

const { get, post, access } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  access: { level: 8 },
}));
// `get` answers the gateway config read alone: the tab reads other things too.
vi.mock("src/utils/axios", () => ({
  default: {
    get: (url) =>
      url === "/agentcc/gateways/gw-1/config/"
        ? get(url)
        : Promise.reject(new Error("not part of this test")),
    post,
  },
  endpoints: {
    gateway: { config: (id) => `/agentcc/gateways/${id}/config/` },
    settings: { v2: { retentionUpdate: "/usage/v2/retention/update/" } },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: access.level }),
}));

// As the editor renders the tab: with the gateway config it reads. `kept` is a
// config that the page read half a minute before.
function Tab({ kept, onFindGateway }) {
  const queryClient = useQueryClient();
  React.useState(() => {
    if (kept) {
      queryClient.setQueryData(
        [GATEWAY_CONFIG_QUERY_KEY, "gw-1"],
        kept.data.result,
        { updatedAt: Date.now() - 30000 },
      );
    }
  });
  return (
    <SecurityConfigTab
      privacy={{}}
      onPrivacyChange={vi.fn()}
      onIpAclChange={vi.fn()}
      onToolPolicyChange={vi.fn()}
      gatewayConfigQuery={useGatewayConfig(onFindGateway ? null : "gw-1")}
      onFindGateway={onFindGateway}
    />
  );
}
Tab.propTypes = { kept: PropTypes.object, onFindGateway: PropTypes.func };

const applied = (mode, logging = { request_logging: mode !== "off" }) => ({
  data: { result: { gateway_log_storage_mode: mode, logging } },
});
const section = () => within(screen.getByTestId("gateway-log-storage-section"));
const select = () => section().getByRole("combobox");
const choose = (label) => {
  fireEvent.mouseDown(select());
  fireEvent.click(within(screen.getByRole("listbox")).getByText(label));
};
const OFF = "Off: do not store request logs";
const turnOn = async () => {
  choose("Raw gateway logs");
  fireEvent.click(await screen.findByRole("button", { name: "Store logs" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
};
const NOTHING = /This gateway does not log requests/;
// An answer that comes when `send` is called.
const later = () => {
  let send;
  const answer = new Promise((resolve) => {
    send = resolve;
  });
  return [answer, (value) => act(async () => send(value))];
};

describe("SecurityConfigTab gateway request log storage", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    enqueueSnackbar.mockReset();
    access.level = 8;
  });

  it.each([
    ["off", OFF, ["off", "raw_050"]],
    ["raw_050", "Raw gateway logs", ["off", "raw_050"]],
    // It does nothing more than raw logs yet, so only who has it sees it.
    ["observe_100", "Full Observe traces", ["off", "raw_050", "observe_100"]],
  ])(
    "offers the modes somebody can choose, and the one that is applied: %s",
    async (mode, shown, offered) => {
      get.mockResolvedValue(applied(mode));
      render(<Tab />);
      await waitFor(() => expect(select()).toHaveTextContent(shown));
      fireEvent.mouseDown(select());
      const values = within(screen.getByRole("listbox"))
        .getAllByRole("option")
        .map((option) => option.getAttribute("data-value"));
      expect(values).toEqual(offered);
    },
  );

  it("asks once before somebody leaves a mode that nobody can choose again", async () => {
    get.mockResolvedValue(applied("observe_100"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() =>
      expect(select()).toHaveTextContent("Full Observe traces"),
    );
    choose("Raw gateway logs");
    const words = /You cannot choose Full Observe traces again for now\./;
    expect(await screen.findByText(words)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText(words)).toBeNull());
    expect(post).not.toHaveBeenCalled();
    expect(select()).toHaveTextContent("Full Observe traces");

    choose("Raw gateway logs");
    fireEvent.click(await screen.findByRole("button", { name: "Change mode" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "raw_050",
      }),
    );
  });

  it("shows an aliased saved mode under its canonical option", async () => {
    get.mockResolvedValue(applied("indexed"));
    render(<Tab />);
    await waitFor(() =>
      expect(select()).toHaveTextContent("Full Observe traces"),
    );
  });

  it("shows no mode and takes no choice before the config is read", () => {
    get.mockReturnValue(new Promise(() => {}));
    render(<Tab />);
    expect(select()).toHaveAttribute("aria-disabled", "true");
    expect(select()).not.toHaveTextContent("Raw gateway logs");
  });

  it("shows Off when it is applied and turns storage on", async () => {
    get.mockResolvedValueOnce(applied("off"));
    get.mockResolvedValue(applied("raw_050"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    await turnOn();
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "raw_050",
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Gateway request log storage updated",
        { variant: "success" },
      ),
    );
    // Read again, so the box and the banners follow what is applied.
    expect(get).toHaveBeenCalledTimes(2);
    expect(select()).toHaveTextContent("Raw gateway logs");
  });

  it("asks before it begins to store, and saves nothing on Cancel", async () => {
    get.mockResolvedValue(applied("off"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    choose("Raw gateway logs");
    const words =
      /The text of new requests and answers is stored from now on\./;
    expect(await screen.findByText(words)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText(words)).toBeNull());
    expect(post).not.toHaveBeenCalled();
    expect(select()).toHaveTextContent(OFF);
  });

  it("asks again when it opens, and shows no mode before the answer", async () => {
    const [answer, send] = later();
    get.mockReturnValueOnce(answer);
    render(<Tab kept={applied("off")} />);
    expect(select()).not.toHaveTextContent(OFF);
    expect(select()).toHaveAttribute("aria-disabled", "true");
    expect(
      section().getByText("Reading the mode that is applied."),
    ).toBeInTheDocument();
    await send(applied("raw_050"));
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    expect(select()).not.toHaveAttribute("aria-disabled", "true");
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("sends the mode that is shown when it is chosen", async () => {
    get.mockResolvedValue(applied("off"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    choose(OFF);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/usage/v2/retention/update/", {
        gateway_log_storage_mode: "off",
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("does not say that nothing is stored while storage is turned on", async () => {
    const [saved, answerSave] = later();
    const [read, answerRead] = later();
    get.mockResolvedValueOnce(applied("off"));
    get.mockReturnValueOnce(read);
    post.mockReturnValue(saved);
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    await turnOn();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(select()).toHaveTextContent("Raw gateway logs");
    expect(section().queryByText(NOTHING)).toBeNull();
    await answerSave({ data: { status: true } });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(section().queryByText(NOTHING)).toBeNull();
    await answerRead(applied("raw_050"));
    await waitFor(() =>
      expect(select()).not.toHaveAttribute("aria-disabled", "true"),
    );
    expect(select()).toHaveTextContent("Raw gateway logs");
    expect(section().queryByText(NOTHING)).toBeNull();
  });

  it("does not report a mode it could not read again as updated", async () => {
    get.mockResolvedValueOnce(applied("off"));
    get.mockRejectedValue(new Error("unavailable"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    await turnOn();
    expect(
      await section().findByText("The log storage mode could not be read."),
    ).toBeInTheDocument();
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Gateway request log storage saved, but the applied mode could not be read again",
      { variant: "warning" },
    );
  });

  it("says so when there is no gateway to ask, and looks for it on request", () => {
    const find = vi.fn();
    render(<Tab onFindGateway={find} />);
    expect(section().getByText(/No gateway was found/)).toBeInTheDocument();
    expect(section().queryByRole("combobox")).toBeNull();
    fireEvent.click(section().getByRole("button", { name: "Try again" }));
    expect(find).toHaveBeenCalledTimes(1);
    expect(get).not.toHaveBeenCalled();
  });

  it("goes back to the applied mode when the save fails", async () => {
    get.mockResolvedValue(applied("raw_050"));
    post.mockRejectedValue(new Error("refused"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to update gateway request log storage",
        { variant: "error" },
      ),
    );
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
  });

  it("shows the mode that a save applied although its answer was lost", async () => {
    get.mockResolvedValueOnce(applied("raw_050"));
    get.mockResolvedValue(applied("off"));
    post.mockRejectedValue(new Error("Network Error"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    await waitFor(() => expect(select()).not.toHaveAttribute("aria-disabled"));
    expect(select()).toHaveTextContent(OFF);
    expect(enqueueSnackbar.mock.calls).toEqual([
      ["Gateway request log storage updated", { variant: "success" }],
    ]);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("does not guess when neither the save nor the read after it is answered", async () => {
    get.mockResolvedValueOnce(applied("raw_050"));
    get.mockRejectedValue(new Error("Network Error"));
    post.mockRejectedValue(new Error("Network Error"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    expect(
      await section().findByText("The log storage mode could not be read."),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        [
          "No clear answer came, so it is not certain that gateway request log storage was updated",
          { variant: "warning" },
        ],
      ]),
    );
  });

  it("says at once that a save was refused, and takes the next one", async () => {
    get.mockResolvedValue(applied("raw_050"));
    post.mockRejectedValueOnce({ statusCode: 403, result: "Not allowed" });
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        ["Not allowed", { variant: "error" }],
      ]),
    );
    expect(get).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    choose(OFF);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  });

  it("saves once on a double click", async () => {
    get.mockResolvedValue(applied("raw_050"));
    post.mockResolvedValue({ data: { status: true } });
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent("Raw gateway logs"));
    fireEvent.mouseDown(select());
    const off = within(screen.getByRole("listbox")).getByText(OFF);
    fireEvent.click(off);
    fireEvent.click(off);
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the read fails", () => Promise.reject(new Error("unavailable"))],
    ["the config names no mode", async () => ({ data: { result: {} } })],
  ])("says so when %s, and reads again on request", async (_, answer) => {
    get.mockImplementationOnce(answer);
    get.mockResolvedValue(applied("off"));
    render(<Tab />);
    expect(
      await section().findByText("The log storage mode could not be read."),
    ).toBeInTheDocument();
    expect(section().queryByRole("combobox")).toBeNull();
    fireEvent.click(section().getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
  });

  it("says when the gateway itself logs nothing", async () => {
    get.mockResolvedValue(applied("raw_050", { request_logging: false }));
    render(<Tab />);
    expect(await section().findByText(NOTHING)).toBeInTheDocument();
  });

  it("does not let a member change the mode", async () => {
    access.level = 3;
    get.mockResolvedValue(applied("off"));
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    expect(select()).toHaveAttribute("aria-disabled", "true");
  });

  it.each([
    [
      "the server's reason",
      {
        statusCode: 403,
        code: "upgrade_required",
        result:
          "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
      },
      "Paid gateway log storage modes require an active Team, Business, or Enterprise plan.",
    ],
    [
      "the reason of a refused value",
      {
        statusCode: 400,
        result:
          "Paid gateway log storage modes require an active Team or Business plan.",
      },
      "Paid gateway log storage modes require an active Team or Business plan.",
    ],
    [
      "its own message when the server gave no answer",
      { message: "Network Error", transportCode: "ERR_NETWORK" },
      "Failed to update gateway request log storage",
    ],
  ])("shows %s once when a change is refused", async (_, error, shown) => {
    get.mockResolvedValue(applied("off"));
    post.mockRejectedValue(error);
    render(<Tab />);
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
    await turnOn();
    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([
        [shown, { variant: "error" }],
      ]),
    );
    await waitFor(() => expect(select()).toHaveTextContent(OFF));
  });
});
