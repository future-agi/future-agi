import { useEffect } from "react";

/**
 * While something runs that ends with this window, the browser asks before the
 * window is closed or loaded again.
 */
export default function useLeaveWarning(running) {
  useEffect(() => {
    if (!running) return undefined;
    const ask = (event) => {
      event.preventDefault();
      // Older browsers ask only when this is set.
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  }, [running]);
}
