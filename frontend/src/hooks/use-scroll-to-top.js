import { useEffect } from "react";
import { useLocation } from "react-router-dom";

// ----------------------------------------------------------------------

export function scrollPageToTop() {
  if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
    window.scrollTo(0, 0);
  }
  if (typeof document !== "undefined") {
    document.querySelectorAll("main").forEach((container) => {
      if (typeof container.scrollTo === "function") {
        container.scrollTo(0, 0);
      }
      container.scrollTop = 0;
      container.scrollLeft = 0;
    });
  }
}

export function useScrollToTop() {
  const { pathname } = useLocation();

  useEffect(() => {
    scrollPageToTop();
  }, [pathname]);

  return null;
}
