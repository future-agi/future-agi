/* eslint-disable react-refresh/only-export-components */
import React, { forwardRef, memo, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Icon as OfflineIcon } from "@iconify/react/offline";

import { hasRegisteredIcon, registerOfflineIcon } from "./registry";

// This entry point contains no API module, providers, cache or network loader.
// The Vite alias also covers callers that import Icon without the MUI wrapper.
export const ICONIFY_API_ENABLED = false;

export function iconExists(name) {
  return typeof name === "string" && hasRegisteredIcon(name);
}

export function addIcon(name, data) {
  if (typeof name === "string" && data) {
    registerOfflineIcon(name, data);
  }
}

export function addCollection(collection) {
  if (!collection || typeof collection !== "object") return;
  const prefix = collection.prefix || "";
  const icons = collection.icons || {};
  const defaultWidth = collection.width;
  const defaultHeight = collection.height;
  Object.entries(icons).forEach(([key, data]) => {
    if (!data) return;
    const fullName = prefix ? `${prefix}:${key}` : key;
    registerOfflineIcon(fullName, {
      ...(defaultWidth !== undefined ? { width: defaultWidth } : {}),
      ...(defaultHeight !== undefined ? { height: defaultHeight } : {}),
      ...data,
    });
  });
}

const missingIcon = {
  width: 24,
  height: 24,
  body: '<rect x="2" y="2" width="20" height="20" rx="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M9 8a3 3 0 1 1 4 2.83c-.8.3-1 1-1 2.17m0 3v1" fill="none" stroke="currentColor" stroke-width="2"/>',
};

const MemoOfflineIcon = memo(OfflineIcon);

export const Icon = forwardRef(({ icon, className, onLoad, ...props }, ref) => {
  // Iconify accepts the legacy "gg-check-o" spelling as well as "gg:check-o".
  const name =
    typeof icon === "string" && !icon.includes(":")
      ? icon.replace(/^([a-z0-9]+)-/, "$1:")
      : icon;
  const isName = typeof name === "string";
  const missing = isName && !hasRegisteredIcon(name);
  const resolvedIcon = missing ? missingIcon : name;
  const hasResolvedIcon =
    isName ||
    (resolvedIcon !== null &&
      typeof resolvedIcon === "object" &&
      typeof resolvedIcon.body === "string");
  const { children, ...iconProps } = props;
  const loaded = useRef(null);
  useEffect(() => {
    if (!isName || missing) {
      loaded.current = null;
      return;
    }
    if (loaded.current !== icon) {
      loaded.current = icon;
      onLoad?.(icon);
    }
  }, [icon, isName, missing, onLoad]);
  return (
    <MemoOfflineIcon
      {...iconProps}
      ref={ref}
      className={
        [
          className,
          ...(isName
            ? [
                "iconify",
                missing
                  ? "iconify--fallback"
                  : `iconify--${name.split(":")[0]}`,
              ]
            : []),
        ]
          .filter(Boolean)
          .join(" ") || undefined
      }
      icon={resolvedIcon}
      {...(missing
        ? {
            "data-missing-icon": icon,
            ...(import.meta.env.DEV || import.meta.env.MODE === "test"
              ? {
                  "aria-label": `Missing offline icon: ${icon}`,
                  "aria-hidden": false,
                  role: "img",
                }
              : {}),
          }
        : {})}
    >
      {hasResolvedIcon ? undefined : children}
    </MemoOfflineIcon>
  );
});
Icon.displayName = "OfflineIcon";
Icon.propTypes = {
  icon: PropTypes.oneOfType([PropTypes.string, PropTypes.object]).isRequired,
  className: PropTypes.string,
  onLoad: PropTypes.func,
  children: PropTypes.node,
};
