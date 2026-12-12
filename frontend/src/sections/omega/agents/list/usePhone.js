import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";

const NO_MATCH = {
  matches: false,
  addListener: () => undefined,
  removeListener: () => undefined,
  addEventListener: () => undefined,
  removeEventListener: () => undefined,
};

// A browser (or a reset test double) may answer matchMedia with nothing; that
// reads as "not a phone" rather than breaking the page.
const safeMatchMedia = (query) =>
  (typeof window !== "undefined" && window.matchMedia?.(query)) || NO_MATCH;

/** True on a phone-width viewport (below the sm breakpoint). */
export default function usePhone() {
  const theme = useTheme();
  return useMediaQuery(theme.breakpoints.down("sm"), {
    matchMedia: safeMatchMedia,
  });
}
