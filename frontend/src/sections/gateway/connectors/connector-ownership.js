import {
  APP_STATUS,
  currentProvider,
  isApiKeyApp,
  isByoOAuthApp,
  isManagedInstantApp,
  isOAuthApp,
} from "./catalog-model";
import { CONNECTION_SCOPES, defaultConnectionScope } from "./connection-scope";

/**
 * Resolves pre-connect ownership and authorization labels for a connector tile
 * so users see personal vs. workspace access and who can authorize it before
 * opening the detail drawer.
 */
export function resolveTileOwnership(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return null;

  const provider = currentProvider(app) || app.providers?.[0] || null;
  const credMode = provider?.credential?.mode || null;
  const credKind = provider?.credential?.kind || null;

  let ownershipLabel = null;
  let authorizer = null;

  if (isManagedInstantApp(app)) {
    ownershipLabel = "Workspace shared";
    authorizer = "Owner or Admin";
  } else if (credKind === "oauth" || isOAuthApp(app) || isByoOAuthApp(app)) {
    const isPersonal =
      credMode === "per_user" ||
      (credMode !== "shared" &&
        defaultConnectionScope(app.id) === CONNECTION_SCOPES.PERSONAL);
    if (isPersonal) {
      ownershipLabel = "Personal OAuth";
      authorizer = "Any member";
    } else {
      ownershipLabel = "Workspace OAuth";
      authorizer = "Owner or Admin";
    }
  } else if (credKind === "api_key" || isApiKeyApp(app)) {
    if (credMode === "per_user") {
      ownershipLabel = "Personal API key";
      authorizer = "Any member";
    } else {
      ownershipLabel = "Shared API key";
      authorizer = "Owner or Admin";
    }
  } else if (credMode === "none") {
    ownershipLabel = "Workspace connection";
    authorizer = "Owner or Admin";
  }

  if (!ownershipLabel) return null;
  return {
    ownershipLabel,
    authorizer,
    tileLabel: `${ownershipLabel} · ${authorizer}`,
  };
}
