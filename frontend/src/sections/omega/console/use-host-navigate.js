// The Console's own product menu has a "Future AGI" entry. Picking it posts
// {type: 'embed.navigate', path} from the frame to this page, which then moves
// Future AGI to that path (by default /dashboard).
//
// The embed bridge only speaks the parent-to-child direction of
// embed.navigate, so this page listens for the child-to-parent one itself,
// with the same rules the bridge applies to every child message: the message
// must come from the frame's own window AND from the frame's expected origin,
// only after the handshake has given the frame its key, and the path must be
// a plain same-site path (normalizeEmbedPath). Anything else is ignored.
//
// The same listener takes embed.host-page: a Console entry whose page lives in
// Future AGI (e.g. Skills) asks this page to open it, under the same rules.
import { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { signOutToSignIn } from "src/auth/sign-out";

import { EMBED_MESSAGE, normalizeEmbedPath } from "src/sections/omega/embed";
import {
  HOST_PAGE_MESSAGE,
  HOST_PAGE_PATHS,
  readHostPage,
} from "src/sections/omega/embed/host-page";

const FRAME_SELECTOR = '[data-testid="omega-embed-frame"]';

/**
 * @param {object} options
 * @param {{ current: HTMLElement | null }} options.containerRef  wraps the EmbeddedSurface
 * @param {string | null} options.expectedOrigin  the only origin the frame may speak from
 * @param {boolean} options.enabled  true once the frame holds its key
 * @param {Window} [options.hostWindow]
 */
export function useHostNavigateMessages({
  containerRef,
  expectedOrigin,
  enabled,
  hostWindow = window,
}) {
  const navigate = useNavigate();
  const { logout } = useSafeAuthContext();
  const latest = useRef({ navigate, enabled, logout });
  latest.current = { navigate, enabled, logout };

  useEffect(() => {
    if (!expectedOrigin) return undefined;
    const onMessage = (event) => {
      if (!latest.current.enabled) return;
      const data = event.data;
      if (!data || typeof data !== "object") return;
      const isHostPage = data.type === HOST_PAGE_MESSAGE;
      if (data.type !== EMBED_MESSAGE.navigate && !isHostPage) return;
      if (event.origin !== expectedOrigin) return;
      const frame = containerRef.current?.querySelector(FRAME_SELECTOR);
      if (!frame?.contentWindow || event.source !== frame.contentWindow) return;
      if (isHostPage) {
        const request = readHostPage(data);
        if (!request) return;
        if (request.target === "logout") {
          // The account menu's own sign-out, ending on the sign-in page.
          if (latest.current.logout)
            signOutToSignIn(latest.current.logout, latest.current.navigate);
          return;
        }
        latest.current.navigate(HOST_PAGE_PATHS[request.target]);
        return;
      }
      const path = normalizeEmbedPath(data.path);
      if (!path) return;
      latest.current.navigate(path);
    };
    hostWindow.addEventListener("message", onMessage);
    return () => hostWindow.removeEventListener("message", onMessage);
  }, [containerRef, expectedOrigin, hostWindow]);
}
