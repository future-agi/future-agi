import React from "react";
import { Navigate, useParams } from "react-router";
import { useExperimentSurface } from "./experimentsBasic";

// Compare routes use the shared experiment surface: prototype mode or
// SHOW_UNRELEASED_PARTS selects DSX, regardless of experimentsBasic.
// The explicit classic profile redirects these deep links to the dataset.
// Route visibility does not imply that every backend read is available;
// the side-by-side page separately checks its task-read contract.

/** The dataset page a hidden compare deep link lands on. Pure. */
export function compareFallbackPath(datasetId) {
  return datasetId ? `/dashboard/develop/${datasetId}` : "/dashboard/develop";
}

/**
 * `null` for the DSX surface (prototype or show-unreleased); otherwise the
 * redirect element returned by a page in the explicit classic profile.
 */
export function useDsxOnlyCompareRedirect() {
  const surface = useExperimentSurface();
  const { dataset } = useParams();
  if (surface === "dsx") return null;
  return <Navigate to={compareFallbackPath(dataset)} replace />;
}

/**
 * Return `value` when it is a safe in-app path (starts with a single slash,
 * no backslash, same origin, no userinfo), else `null`. Pure helper shared by
 * TaskCompare, TaskCompareBoundary and useWorkspaceActions.
 */
export function inAppPath(value) {
  if (typeof value !== "string" || !/^\/(?![/\\])/.test(value)) return null;
  if (value.includes("\\")) return null;
  try {
    const { origin } = window.location;
    const url = new URL(value, origin);
    if (url.origin !== origin || url.username || url.password) return null;
    return `${url.pathname}${url.search}${url.hash}`;
  } catch {
    return null;
  }
}
