import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import OverviewTab from "../detail/OverviewTab";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

const deployment = vi.hoisted(() => ({ display_mode: "oss", features: {} }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: deployment, isLoading: false }),
}));

beforeEach(() => {
  deployment.display_mode = "oss";
});

const SMALL = sandboxView({
  size: "small",
  limits: { cpus: 0.5, memoryMb: 1024, pidsLimit: 256 },
});
/** Answers a resize like the server: the receipt, and the sandbox as it is now. */
const resized = vi.fn(async (_id, { cpu = 0.5, memoryMb = 1024 }) => ({
  resize: { hourlyRateUsd: 0.5 },
  sandbox: {
    ...SMALL,
    size: null,
    limits: { cpus: cpu, memoryMb, pidsLimit: 256 },
  },
}));
const show = (sandbox = SMALL, resize = resized, caps = CAPS_V2) =>
  renderSandboxes(<OverviewTab sandbox={sandbox} caps={caps} />, {
    api: fakeApi({ resize }),
  });
const box = () => within(screen.getByTestId("sandbox-live-resize"));
const cpu = () => box().getByLabelText("vCPU");
const memory = () => box().getByLabelText("Memory");
const options = async (field) => {
  fireEvent.mouseDown(field);
  const found = await screen.findAllByRole("option");
  return found.map((option) => option.textContent.trim());
};
const pick = async (field, name) => {
  fireEvent.mouseDown(field);
  fireEvent.click(await screen.findByRole("option", { name }));
};
const button = () => box().getByTestId("resize-apply-button");
const apply = () => fireEvent.click(button());

describe("the size of a running sandbox", () => {
  it("starts from the size it has and sends only what was picked", async () => {
    resized.mockClear();
    show();
    expect(cpu()).toHaveTextContent("0.5 vCPU");
    expect(memory()).toHaveTextContent("1 GiB");
    expect(button()).toBeDisabled();
    // Nobody picked anything, so there is no command to copy either.
    expect(box().queryByText(/omega sandbox resize/)).toBeNull();
    await pick(memory(), "2 GiB");
    // Another window may have changed the processor since this page looked.
    expect(box().getByText(/omega sandbox resize/)).toHaveTextContent(
      /--memory 2048$/,
    );
    apply();
    await waitFor(() =>
      expect(resized).toHaveBeenCalledWith(SMALL.id, { memoryMb: 2048 }),
    );
    expect(await screen.findByTestId("resize-receipt")).toHaveTextContent(
      "0.5 vCPU / 2 GiB",
    );
  });

  it("keeps a size that is not in the list", () => {
    show(
      sandboxView({ limits: { cpus: 0.7, memoryMb: 1536, pidsLimit: 256 } }),
    );
    expect(cpu()).toHaveTextContent("0.7 vCPU");
    expect(memory()).toHaveTextContent("1.5 GiB");
  });

  it("offers only sizes this server allows", async () => {
    show();
    expect(await options(cpu())).toEqual(["0.5 vCPU", "1 vCPU", "2 vCPU"]);
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(await options(memory())).toEqual(["1 GiB", "2 GiB", "4 GiB"]);
  });

  it("says the largest size when the server refuses one, and no word about a plan", async () => {
    show(
      SMALL,
      vi.fn(async () => {
        throw Object.assign(
          new Error("Omega could not complete the request."),
          {
            status: 422,
            code: "quota_exceeded",
            detail: { field: "cpu", max: 1 },
          },
        );
      }),
    );
    await pick(cpu(), "2 vCPU");
    apply();
    const error = await screen.findByTestId("resize-error");
    expect(error).toHaveTextContent(
      "One sandbox can have at most 1 vCPU here.",
    );
    expect(error).not.toHaveTextContent(/plan/i);
  });

  it("has nothing to apply when the size it has is picked again", async () => {
    show();
    await pick(cpu(), "1 vCPU");
    expect(button()).toBeEnabled();
    await pick(cpu(), "0.5 vCPU");
    expect(button()).toBeDisabled();
  });

  it("takes no other choice while one is applied", async () => {
    let answer;
    show(SMALL, () => new Promise((resolve) => (answer = resolve)));
    await pick(memory(), "2 GiB");
    apply();
    await waitFor(() => expect(button()).toHaveTextContent("Applying"));
    for (const field of [cpu(), memory()])
      expect(field).toHaveAttribute("aria-disabled", "true");
    await act(async () => answer(await resized(SMALL.id, { memoryMb: 2048 })));
    expect(cpu()).not.toHaveAttribute("aria-disabled");
  });

  /** A page whose sandbox and limits the test can change. */
  function changing(sandbox, caps, resize = resized) {
    let set;
    const Page = () => {
      const [now, setNow] = React.useState({ sandbox, caps });
      set = (next) => act(() => setNow((before) => ({ ...before, ...next })));
      return <OverviewTab {...now} />;
    };
    renderSandboxes(<Page />, { api: fakeApi({ resize }) });
    return (next) => set(next);
  }

  it("drops a choice that is not offered once the limits are known", async () => {
    const set = changing(SMALL);
    await pick(cpu(), "16 vCPU");
    expect(cpu()).toHaveTextContent("16 vCPU");
    set({ caps: CAPS_V2 });
    expect(cpu()).toHaveTextContent("0.5 vCPU");
    expect(button()).toBeDisabled();
  });

  it("drops every choice when the size turns out to be fixed", async () => {
    const big = sandboxView({ limits: { cpus: 0.5, memoryMb: 4096 } });
    const set = changing(big);
    await pick(cpu(), "2 vCPU");
    await pick(memory(), "1 GiB");
    set({ caps: { ...CAPS_V2, customLimits: false } });
    expect(cpu()).toHaveTextContent("0.5 vCPU");
    expect(memory()).toHaveTextContent("4 GiB");
    expect(box().queryByTestId("resize-less-memory")).toBeNull();
    expect(box().queryByText(/omega sandbox resize/)).toBeNull();
  });

  it("leaves a GPU alone that nobody picked here", async () => {
    resized.mockClear();
    const caps = { ...CAPS_V2, gpuSupported: true };
    const set = changing({ ...SMALL, gpu: null }, caps);
    // A teammate attaches one meanwhile.
    set({ sandbox: { ...SMALL, gpu: "A10G" } });
    expect(button()).toBeDisabled();
    await pick(memory(), "2 GiB");
    await act(async () => apply());
    expect(resized).toHaveBeenCalledWith(SMALL.id, { memoryMb: 2048 });
  });

  it("can't be changed where only the named sizes are offered, and says so", () => {
    show(SMALL, resized, { ...CAPS_V2, customLimits: false });
    expect(button()).toBeDisabled();
    expect(cpu()).toHaveAttribute("aria-disabled", "true");
    expect(box().getByTestId("resize-fixed")).toHaveTextContent(
      "To get another size, make a new sandbox.",
    );
  });

  it("doesn't advise a new sandbox where none can be made", () => {
    show(SMALL, resized, {
      ...CAPS_V2,
      customLimits: false,
      createRefusal: { field: "size", reason: "No size is offered here." },
    });
    const says = box().getByTestId("resize-fixed");
    expect(says).toHaveTextContent("It keeps the size it has now.");
    expect(says).not.toHaveTextContent("new sandbox");
  });

  it("doesn't advise a new sandbox where only this size is offered", () => {
    const [small] = CAPS_V2.sizes;
    const caps = { ...CAPS_V2, customLimits: false, sizes: [small] };
    show(SMALL, resized, caps);
    expect(box().getByTestId("resize-fixed")).not.toHaveTextContent(
      "new sandbox",
    );
  });

  it("says before less memory is applied what that can do", async () => {
    show(sandboxView({ limits: { cpus: 1, memoryMb: 4096, pidsLimit: 256 } }));
    expect(box().queryByTestId("resize-less-memory")).toBeNull();
    await pick(memory(), "1 GiB");
    expect(box().getByTestId("resize-less-memory")).toHaveTextContent(
      "Programs in this sandbox that use more than 1 GiB now can be ended by this.",
    );
  });

  it("shows the size it has when it goes to sleep after a choice", async () => {
    const set = changing(SMALL, CAPS_V2);
    await pick(cpu(), "2 vCPU");
    await pick(memory(), "4 GiB");
    set({ sandbox: { ...SMALL, state: "hibernated" } });
    expect(cpu()).toHaveTextContent("0.5 vCPU");
    expect(memory()).toHaveTextContent("1 GiB");
    expect(box().queryByText(/omega sandbox resize/)).toBeNull();
    // The choice is still there when it runs again.
    set({ sandbox: SMALL });
    expect(cpu()).toHaveTextContent("2 vCPU");
  });

  it("forgets a choice that was put back, also when somebody else changes the size", async () => {
    const set = changing(SMALL, CAPS_V2);
    await pick(memory(), "2 GiB");
    await pick(memory(), "1 GiB");
    set({ sandbox: { ...SMALL, limits: { cpus: 0.5, memoryMb: 4096 } } });
    expect(memory()).toHaveTextContent("4 GiB");
    expect(button()).toBeDisabled();
  });

  it("says that it is not known when no answer came, until the new size is there", async () => {
    const lost = Object.assign(
      new Error("Your browser couldn't reach Omega."),
      {
        state: "unavailable",
        code: "network_error",
      },
    );
    const set = changing(SMALL, CAPS_V2, async () => {
      throw lost;
    });
    await pick(cpu(), "2 vCPU");
    apply();
    expect(await screen.findByTestId("resize-error")).toHaveTextContent(
      "It is not known whether the size was changed.",
    );
    expect(button()).toBeEnabled();
    set({ sandbox: { ...SMALL, limits: { cpus: 2, memoryMb: 1024 } } });
    expect(screen.queryByTestId("resize-error")).toBeNull();
    expect(button()).toBeDisabled();
    // Somebody else changes it again: nothing is picked here any more.
    set({ sandbox: { ...SMALL, limits: { cpus: 1, memoryMb: 1024 } } });
    expect(cpu()).toHaveTextContent("1 vCPU");
    expect(button()).toBeDisabled();
    expect(screen.queryByTestId("resize-error")).toBeNull();
  });

  it("says that it is not known when the answer broke off", async () => {
    show(SMALL, async () => {
      throw new TypeError("Failed to fetch");
    });
    await pick(cpu(), "2 vCPU");
    apply();
    expect(await screen.findByTestId("resize-error")).toHaveTextContent(
      "It is not known whether the size was changed.",
    );
  });

  it("takes a refusal away once another size is picked", async () => {
    const refused = vi.fn(async () => {
      throw Object.assign(new Error("Too large for this workspace."), {
        status: 422,
        code: "quota_exceeded",
      });
    });
    show(SMALL, refused);
    await pick(cpu(), "2 vCPU");
    apply();
    // This server has no plans.
    expect((await screen.findByTestId("resize-error")).textContent).toBe(
      "Too large for this workspace.",
    );
    await pick(cpu(), "1 vCPU");
    expect(screen.queryByTestId("resize-error")).toBeNull();
  });

  it("takes from the server whether the sandbox got larger or smaller", async () => {
    // The page still thinks it has 1 GiB; somebody had given it 4.
    show(SMALL, async (id, input) => {
      const answer = await resized(id, input);
      return {
        ...answer,
        resize: { ...answer.resize, direction: "downscale" },
      };
    });
    await pick(memory(), "2 GiB");
    apply();
    expect(await screen.findByTestId("resize-receipt")).toHaveTextContent(
      "Downscale applied",
    );
  });

  it("can't be changed while the sandbox sleeps, and says so", () => {
    show({ ...SMALL, state: "hibernated" });
    expect(box().getByTestId("resize-apply-button")).toBeDisabled();
    expect(box().getByTestId("resize-asleep")).toHaveTextContent(
      "Resume it first",
    );
  });

  it("puts the new size on the page with the answer, not at the next look", async () => {
    const { queryClient } = show();
    await pick(cpu(), "2 vCPU");
    await act(async () => apply());
    await screen.findByTestId("resize-receipt");
    const [[, held]] = queryClient.getQueriesData({
      predicate: ({ queryKey }) =>
        queryKey.length === 4 && queryKey[3] === SMALL.id,
    });
    expect(held.limits.cpus).toBe(2);
  });
});

describe("prices by the hour", () => {
  it("are not shown on a self-hosted server", async () => {
    show();
    expect(screen.getByTestId("sandbox-live-resize").textContent).not.toMatch(
      /\$|billing/i,
    );
    await pick(cpu(), "1 vCPU");
    apply();
    expect(
      (await screen.findByTestId("resize-receipt")).textContent,
    ).not.toContain("$");
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("create-rate-badge")).toBeNull();
  });

  it("are shown where they are charged, with the server's rate after a change", async () => {
    deployment.display_mode = "cloud";
    show();
    expect(screen.getByTestId("sandbox-live-resize").textContent).toMatch(
      /Estimated rate: Standard \$/,
    );
    await pick(cpu(), "1 vCPU");
    apply();
    expect(await screen.findByTestId("resize-receipt")).toHaveTextContent(
      "($0.5000/h)",
    );
  });
});
