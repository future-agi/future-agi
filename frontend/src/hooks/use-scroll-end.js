import { useLayoutEffect, useRef, useState } from "react";

/**
 * Calls `callBack` when the bound element is scrolled to within 5px of its end.
 *
 * Returns a stable callback ref. React calls it with each node it attaches and
 * with null when that node goes away, so the scroll listener follows the
 * actual node: a node that unmounts and mounts again (a drawer closed and
 * reopened, a tab switch, a keyed remount) is bound again without any
 * dependency change. The ref also exposes `.current` for callers that read
 * the node or list the ref in effect dependencies.
 *
 * The listener always calls the latest `callBack`. The second argument is
 * accepted for existing callers and is no longer needed.
 */
export const useScrollEnd = (callBack, _deps) => {
  const latestCallBack = useRef(callBack);
  useLayoutEffect(() => {
    latestCallBack.current = callBack;
  });

  const [scrollRef] = useState(() => {
    let detach = null;
    const bind = (node) => {
      if (bind.current === node) return;
      if (detach) detach();
      detach = null;
      bind.current = node;
      if (!node) return;
      const handleScroll = () => {
        const { scrollTop, scrollHeight, clientHeight } = node;
        if (scrollTop + clientHeight >= scrollHeight - 5) {
          latestCallBack.current?.();
        }
      };
      node.addEventListener("scroll", handleScroll);
      detach = () => node.removeEventListener("scroll", handleScroll);
    };
    bind.current = null;
    return bind;
  });

  return scrollRef;
};
