import { useLocation } from "react-router-dom";

// ----------------------------------------------------------------------

export function useActiveLink(path, _deep = true) {
  const { pathname } = useLocation();

  // const normalActive = path
  //   ? !!matchPath({ path, end: true }, pathname)
  //   : false;

  // const deepActive = path ? !!matchPath({ path, end: false }, pathname) : false;

  // return deep ? deepActive : normalActive;
  return pathname.startsWith(path);
}

// An item can claim, or give up, pages outside its own path: `activeMatch`
// makes it active on matching paths, `inactiveMatch` makes it inactive.
export function withActiveMatch(active, item, pathname) {
  if (item.activeMatch?.test(pathname)) return true;
  if (item.inactiveMatch?.test(pathname)) return false;
  return active;
}
