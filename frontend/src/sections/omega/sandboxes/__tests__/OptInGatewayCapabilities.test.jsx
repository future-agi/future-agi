import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import InteractiveTerminal from "../detail/InteractiveTerminal";
import { buildCreatePayload, initialForm } from "../lib/createForm";
import {
  OPT_IN_CAPABILITY_ROUTES,
  OPT_IN_SANDBOX_CAPABILITIES,
  UNSUPPORTED_CAPABILITY_COPY,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";
import { CAPS, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

/**
 * The `sandboxRoutes` keys the console route manifest admits, or will admit once
 * the omega-ee manifest change is on omega-ee dev. Checked in on
 * purpose: a new route added to sandboxesApi.js must be listed here (admitted)
 * or put behind an opt-in capability in routeCapabilities.js, so the console
 * never offers a control whose request the gateway refuses. This
 * list is not read from the manifest; keep it in step with the omega-ee copy.
 *
 * The first block is in today's omega-ee dev manifest (lifecycle there covers
 * hibernate and resume). The second block (a single snapshot, fork, services,
 * resize, code runner, metrics, images, warm pool and auth proxy) and the pause
 * verb arrive with that omega-ee change. Until it lands, those panels stay
 * behind their opt-out caps keys and hide themselves on a 403
 * route_not_in_manifest refusal (SandboxGatewayCapabilities.test.jsx).
 */
const ADMITTED_MANIFEST_ROUTES = Object.freeze([
  "list",
  "settings",
  "one",
  "lifecycle",
  "exec",
  "cancel",
  "files",
  "filesWatch",
  "file",
  "download",
  "upload",
  "folder",
  "move",
  "snapshots",
  "restore",
  "activity",
  "networkPolicy",
  "downloadUrl",
  // Admitted by the omega-ee manifest change (see above).
  "snapshotOne",
  "fork",
  "services",
  "serviceStop",
  "serviceLogs",
  "servicePreviewToken",
  "resize",
  "code",
  "codeRestart",
  "metrics",
  "images",
  "imageBuild",
  "imageOne",
  "imageTag",
  "imageWarm",
  "warmPool",
  "warmPoolPolicy",
  "authProxy",
  "authProxyForward",
]);

const SANDBOX = sandboxView();

/** A real sandboxes API over a recording fetch, so the test sees every request path. */
function recordingApi() {
  const requests = [];
  const fetchImpl = vi.fn(async (url, init = {}) => {
    const method = init.method ?? "GET";
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    requests.push({ url: String(url), method, body });
    const created =
      /\/workspace\/sandboxes$/.test(String(url)) && method === "POST";
    return new Response(
      JSON.stringify(
        created
          ? { sandbox: { ...SANDBOX, id: "sbx_new0000000000000000000000" } }
          : { channel: null, volumes: [] },
      ),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  });
  const real = createSandboxesApi(
    createOmegaClient({
      fetchImpl,
      mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
    }),
  );
  return { real, requests, fetchImpl };
}

const isGatedRequest = ({ url }) =>
  /\/channel\/token$/.test(url) || /\/workspace\/sandboxes\/volumes$/.test(url);

describe("isSandboxRouteEnabled is opt-in for capabilities outside the manifest", () => {
  it.each([
    ["no caps", null],
    ["caps without the keys", {}],
    ["empty features and routes", { features: {}, routes: {} }],
    ["a non-boolean value", { pty: "yes", volumes: 1 }],
  ])("pty and volumes are off with %s", (_, caps) => {
    for (const key of OPT_IN_SANDBOX_CAPABILITIES) {
      expect(isSandboxRouteEnabled(caps, key)).toBe(false);
    }
  });

  it("pty and volumes are on only when caps say true, and any false wins", () => {
    expect(isSandboxRouteEnabled({ pty: true }, "pty")).toBe(true);
    expect(isSandboxRouteEnabled({ volumes: true }, "volumes")).toBe(true);
    expect(isSandboxRouteEnabled({ features: { pty: true } }, "pty")).toBe(
      true,
    );
    expect(
      isSandboxRouteEnabled({ routes: { volumes: true } }, "volumes"),
    ).toBe(true);
    expect(
      isSandboxRouteEnabled({ pty: true, features: { pty: false } }, "pty"),
    ).toBe(false);
  });

  it("manifest routes keep the opt-out behaviour", () => {
    expect(isSandboxRouteEnabled(null, "images")).toBe(true);
    expect(isSandboxRouteEnabled({}, "metrics")).toBe(true);
    expect(
      isSandboxRouteEnabled({ features: { images: false } }, "images"),
    ).toBe(false);
  });
});

describe("PTY and volume controls when the caps reply does not offer them", () => {
  it("shows no PTY button, explains why, and never asks for a channel token", async () => {
    const { real, requests } = recordingApi();
    const api = { ...fakeApi(), channelToken: real.channelToken };
    renderSandboxes(
      <InteractiveTerminal sandbox={SANDBOX} caps={{ ...CAPS }} />,
      {
        api,
      },
    );
    expect(screen.queryByTestId("terminal-pty-connect")).toBeNull();
    expect(screen.queryByTestId("terminal-geometry")).toBeNull();
    expect(screen.getByTestId("terminal-pty-unavailable")).toHaveTextContent(
      UNSUPPORTED_CAPABILITY_COPY.pty,
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(requests.filter(isGatedRequest)).toEqual([]);
  });

  it("gives the server's own reason when it says why there is no live terminal", () => {
    renderSandboxes(
      <InteractiveTerminal
        sandbox={SANDBOX}
        caps={{
          ...CAPS,
          pty: false,
          ptyUnavailableReason: "No outside address is set.",
        }}
      />,
    );
    expect(screen.queryByTestId("terminal-pty-connect")).toBeNull();
    expect(screen.getByTestId("terminal-pty-unavailable")).toHaveTextContent(
      `${UNSUPPORTED_CAPABILITY_COPY.pty} No outside address is set.`,
    );
  });

  it("shows no volume toggle, explains why, and the create body asks for no volume", async () => {
    const { real, requests } = recordingApi();
    const api = {
      ...fakeApi(),
      channelToken: real.channelToken,
      create: vi.fn((...args) => real.create(...args)),
    };
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api },
    );
    expect(screen.queryByTestId("create-volume")).toBeNull();
    expect(screen.queryByTestId("create-volume-toggle")).toBeNull();
    expect(screen.getByTestId("create-volume-unavailable")).toHaveTextContent(
      UNSUPPORTED_CAPABILITY_COPY.volumes,
    );
    fireEvent.click(screen.getByTestId("create-submit"));
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    expect(api.create.mock.calls[0][0]).not.toHaveProperty("volumes");
    await waitFor(() =>
      expect(
        requests.filter(
          (r) => r.method === "POST" && /\/workspace\/sandboxes$/.test(r.url),
        ),
      ).toHaveLength(1),
    );
    const sent = requests.find((r) => r.method === "POST");
    expect(sent.body).not.toBeNull();
    expect(sent.body).not.toHaveProperty("volumes");
    expect(requests.filter(isGatedRequest)).toEqual([]);
  });

  it("drops a volume a stale form still asks for when volumes are unsupported", () => {
    const form = {
      ...initialForm(CAPS),
      persistentVolume: true,
      volumeMountPath: "/workspace/data",
    };
    expect(buildCreatePayload(form, CAPS)).not.toHaveProperty("volumes");
    expect(buildCreatePayload(form)).not.toHaveProperty("volumes");
    expect(
      buildCreatePayload(form, { ...CAPS, volumes: true }).volumes,
    ).toEqual([{ mountPath: "/workspace/data", mode: "rw" }]);
  });

  it("the sandboxes API no longer has a volumes listing call", () => {
    const { real } = recordingApi();
    expect(real.volumes).toBeUndefined();
  });
});

describe("PTY and volume controls when the caps reply offers them", () => {
  it("renders Open live session and the volume toggle", () => {
    const { real } = recordingApi();
    const api = { ...fakeApi(), channelToken: real.channelToken };
    const caps = { ...CAPS, pty: true, volumes: true };
    const { unmount } = renderSandboxes(
      <InteractiveTerminal sandbox={SANDBOX} caps={caps} />,
      { api },
    );
    expect(screen.getByTestId("terminal-pty-connect")).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-pty-unavailable")).toBeNull();
    unmount();

    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api },
    );
    expect(screen.getByTestId("create-volume-toggle")).toBeInTheDocument();
    expect(screen.queryByTestId("create-volume-unavailable")).toBeNull();
  });
});

describe("the PTY gate is what stops the channel token request", () => {
  it("the same terminal does POST channel/token once caps offer PTY and it is clicked", async () => {
    const { real, requests } = recordingApi();
    const api = { ...fakeApi(), channelToken: real.channelToken };
    renderSandboxes(
      <InteractiveTerminal sandbox={SANDBOX} caps={{ ...CAPS, pty: true }} />,
      { api },
    );
    fireEvent.click(screen.getByTestId("terminal-pty-connect"));
    await waitFor(() =>
      expect(
        requests.filter(
          (r) => /\/channel\/token$/.test(r.url) && r.method === "POST",
        ),
      ).toHaveLength(1),
    );
  });

  it("while caps load it shows neither the button nor the note, and the greeting names no PTY state", () => {
    const { real } = recordingApi();
    const api = { ...fakeApi(), channelToken: real.channelToken };
    const { rerender } = renderSandboxes(
      <InteractiveTerminal sandbox={SANDBOX} caps={undefined} />,
      { api },
    );
    expect(screen.queryByTestId("terminal-pty-connect")).toBeNull();
    expect(screen.queryByTestId("terminal-pty-unavailable")).toBeNull();
    expect(screen.getByTestId("terminal-output")).not.toHaveTextContent(
      /not offered/i,
    );
    rerender(
      <InteractiveTerminal sandbox={SANDBOX} caps={{ ...CAPS, pty: true }} />,
    );
    expect(screen.getByTestId("terminal-pty-connect")).toBeInTheDocument();
    expect(screen.getByTestId("terminal-output")).not.toHaveTextContent(
      /not offered/i,
    );
  });
});

describe("route contract: every sandboxesApi route is admitted or opt-in gated", () => {
  const source = fs.readFileSync(
    path.join(
      path.dirname(fileURLToPath(import.meta.url)),
      "../api/sandboxesApi.js",
    ),
    "utf8",
  );
  const called = [
    ...new Set(
      [...source.matchAll(/sandboxRoutes\.([A-Za-z]+)\(/g)].map((m) => m[1]),
    ),
  ];
  const gated = new Set(Object.values(OPT_IN_CAPABILITY_ROUTES).flat());
  const admitted = new Set(ADMITTED_MANIFEST_ROUTES);

  it("finds the calls and every called route exists", () => {
    expect(called.length).toBeGreaterThan(20);
    for (const key of called)
      expect(typeof sandboxRoutes[key]).toBe("function");
  });

  it("each route sandboxesApi.js defines or calls is admitted or gated behind an opt-in capability", () => {
    for (const key of new Set([...Object.keys(sandboxRoutes), ...called])) {
      expect(
        admitted.has(key) || gated.has(key),
        `${key} is neither in ADMITTED_MANIFEST_ROUTES nor behind an opt-in capability`,
      ).toBe(true);
    }
  });

  it("an opt-in route is not also listed as admitted, and its capability is opt-in", () => {
    for (const [capability, keys] of Object.entries(OPT_IN_CAPABILITY_ROUTES)) {
      expect(OPT_IN_SANDBOX_CAPABILITIES).toContain(capability);
      expect(isSandboxRouteEnabled({}, capability)).toBe(false);
      for (const key of keys) {
        expect(admitted.has(key)).toBe(false);
        expect(typeof sandboxRoutes[key]).toBe("function");
      }
    }
  });
});
