import {
  APP_STATUS,
  READINESS_LABELS,
  READINESS_STATUS,
  appStatus,
  confirmedAppCount,
  filterApps,
  heldReason,
} from "./catalog-model";

export const MARKETPLACE_VIEWS = {
  ALL: "all",
  CONNECTED: "connected",
};

export const NOT_CONFIRMED_LABEL = "Not confirmed";
export const NO_CONFIRMED_CONNECTIONS = "No confirmed connections";

// An app the org has saved a server for: it is either confirmed or shows
// why it is not.
export function isAddedApp(app) {
  return (app?.servers || []).length > 0;
}

// Why a saved app is not counted under Connected, in words that name it.
// A failed gateway status read leaves the server unchecked (reachable null),
// so it reads as saved but not confirmed, never as connected.
export function notConfirmedReason(app, readiness) {
  const name = app?.name || "This connector";
  const detail = readiness?.primary?.detail;
  if (detail) return detail;
  if (appStatus(app) === APP_STATUS.COMING_SOON) return heldReason(app);
  switch (readiness?.status) {
    case READINESS_STATUS.UNCONFIRMED:
      return `The gateway can't reach ${name} right now, so agents can't use its tools.`;
    case READINESS_STATUS.SETUP_SAVED:
    case READINESS_STATUS.SETUP_ONLY:
    case READINESS_STATUS.UNCHECKED:
      return `${name} is saved, but the gateway hasn't confirmed it can reach it yet.`;
    case APP_STATUS.NEEDS_KEY:
      return `${name} needs a key before agents can use it.`;
    case APP_STATUS.NOT_CONNECTED:
    case READINESS_STATUS.NOT_SIGNED_IN:
      return `${name} needs a sign-in before agents can use it.`;
    case READINESS_STATUS.REAUTH:
      return `${name} needs a new sign-in before agents can use it.`;
    case APP_STATUS.OFF:
      return `${name} is turned off.`;
    default:
      return READINESS_LABELS[readiness?.status] || heldReason(app);
  }
}

// The rows and counts the Marketplace shows. `readinessFor(app)` returns the
// app's catalogReadiness; Connected and its count use the catalog model's
// filterApps and confirmedAppCount, so the list and the chip always agree.
export function marketplaceState(apps, { view, search }, readinessFor) {
  const list = apps || [];
  const readiness = new Map(list.map((app) => [app, readinessFor(app)]));
  const confirmed = (app) => readiness.get(app)?.confirmed === true;
  const shown = filterApps(
    list,
    {
      view: view === MARKETPLACE_VIEWS.CONNECTED ? "connected" : "all",
      search,
    },
    { confirmed },
  );
  return {
    total: list.length,
    connectedCount: confirmedAppCount(list, confirmed),
    rows: shown.map((app) => {
      const isConfirmed = confirmed(app);
      const added = isAddedApp(app);
      return {
        app,
        confirmed: isConfirmed,
        notConfirmed: added && !isConfirmed,
        reason:
          added && !isConfirmed
            ? notConfirmedReason(app, readiness.get(app))
            : null,
      };
    }),
  };
}
