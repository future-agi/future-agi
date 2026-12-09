import { useLocation } from "react-router-dom";

// ----------------------------------------------------------------------

// A page opened from a leaderboard (`?from=/dashboard/develop/leaderboards/…`,
// its run's full results) stays in the Leaderboards section of the nav.
const SECTIONS_KEPT_FROM = ["/dashboard/develop/leaderboards"];

/** The path the nav matches: the leaderboard a page was opened from, else the page. */
export function navPathname(pathname, search) {
  const from = new URLSearchParams(search ?? "").get("from") ?? "";
  const kept = SECTIONS_KEPT_FROM.some(
    (s) =>
      from.startsWith(s) && ["", "/", "?", "#"].includes(from.charAt(s.length)),
  );
  return kept ? from.split(/[?#]/)[0] : pathname;
}

// `excludes`: child routes with their own nav entry; they do not light this one.
export function useActiveLink(path, _deep = true, excludes = undefined) {
  const location = useLocation();
  const pathname = navPathname(location.pathname, location.search);
  if (excludes?.some((e) => pathname.startsWith(e))) return false;

  // const normalActive = path
  //   ? !!matchPath({ path, end: true }, pathname)
  //   : false;

  // const deepActive = path ? !!matchPath({ path, end: false }, pathname) : false;

  // return deep ? deepActive : normalActive;
  return pathname.startsWith(path);
}
