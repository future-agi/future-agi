// A mock Studio frame for the agents bridge (FA-AGENTS-BRIDGE-SPEC-r1).
// Studio's side is not live yet, so tests stand in for it: they spy on the
// frame window's postMessage (what FA sends) and dispatch MessageEvents on
// this window (what Studio answers), with the source and origin a test picks.
import { vi } from "vitest";

export const STUDIO_URL = "http://127.0.0.1:4191";
export const STUDIO_ORIGIN = "http://127.0.0.1:4191";
export const BRIDGE_FRAME = '[data-testid="studio-agents-frame"]';

/** The hidden bridge frames FA mounted. */
export const bridgeFrames = () => [...document.querySelectorAll(BRIDGE_FRAME)];

/** Mount an iframe as the Studio tab does (EmbeddedSurface), for reuse tests. */
export function mountStudioTabFrame(src = `${STUDIO_URL}/runs?embed=1`) {
  const frame = document.createElement("iframe");
  frame.setAttribute("src", src);
  frame.setAttribute("title", "Omega Studio");
  document.body.appendChild(frame);
  return frame;
}

/**
 * Stand in for Studio inside `frame`. `respond(request, peer)` runs for each
 * message FA posts to the frame. Every postMessage FA makes, to any window,
 * is kept in `peer.posts` as { target, data, targetOrigin }.
 */
export function studioPeer(frame, { origin = STUDIO_ORIGIN, respond } = {}) {
  const win = frame.contentWindow;
  const peer = {
    window: win,
    posts: [],
    requests: [],
    respond: respond || (() => {}),
    /** Studio answers FA: a MessageEvent on this window. */
    say(data, { source = win, from = origin } = {}) {
      window.dispatchEvent(
        new MessageEvent("message", { data, origin: from, source }),
      );
    },
    hello() {
      peer.say({ type: "embed.hello", protocol: "omega-embed/1" });
    },
    result(request, body) {
      peer.say({ type: "embed.agents.result", id: request.id, ...body });
    },
    refuse(request, code, { retryable = false, kind = "setup" } = {}) {
      peer.say({
        type: "embed.agents.refused",
        id: request.id,
        refusal: {
          code,
          cause: `Studio refused: ${code}.`,
          next: "Try again.",
          kind,
          retryable,
        },
      });
    },
  };
  vi.spyOn(win, "postMessage").mockImplementation((data, targetOrigin) => {
    peer.posts.push({ target: "frame", data, targetOrigin });
    if (data?.type === "embed.agents.request") {
      peer.requests.push(data);
      queueMicrotask(() => peer.respond(data, peer));
    }
  });
  return peer;
}

/** Wait until FA has mounted its hidden frame, then stand in for Studio. */
export async function hiddenStudioPeer(options) {
  const frame = await vi.waitFor(() => {
    const [found] = bridgeFrames();
    if (!found) throw new Error("no bridge frame yet");
    return found;
  });
  return { frame, peer: studioPeer(frame, options) };
}
