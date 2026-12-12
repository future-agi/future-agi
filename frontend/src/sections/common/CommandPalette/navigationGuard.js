// A draft that must be asked before the palette takes the person to another
// page. A drawer holding unsaved work registers a guard while it is open:
// `isDirty()` says whether it holds anything, `confirmLeave(proceed)` asks
// the person (the drawer's own "Discard this draft?" dialog) and calls
// `proceed` only once they have chosen to leave.
const guards = [];

/** Register a guard; returns the function that removes it. */
export const registerNavigationGuard = (guard) => {
  guards.push(guard);
  return () => {
    const at = guards.indexOf(guard);
    if (at !== -1) guards.splice(at, 1);
  };
};

/** `navigate`, held behind the open drafts' questions. */
export const guardedNavigate = (navigate) => (to, options) => {
  const holding = guards.find((guard) => guard.isDirty());
  if (!holding) return navigate(to, options);
  holding.confirmLeave(() => navigate(to, options));
  return undefined;
};
