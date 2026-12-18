import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  closeSnackbar,
  SnackbarProvider as NotistackProvider,
} from "notistack";

import Fade from "@mui/material/Fade";
import IconButton from "@mui/material/IconButton";
import GlobalStyles from "@mui/material/GlobalStyles";

import Iconify from "../iconify";
import { StyledIcon, SNACKBAR_AUTO_HIDE_MS } from "./styles";
import ClampedContent from "./ClampedContent";
import {
  syncToastPlacement,
  toastAnchorFor,
  TOAST_LIFT_VAR,
  TOAST_MAXW_VAR,
  TOAST_RIGHT_VAR,
  TOAST_Z_INDEX,
} from "./toastPlacement";
import {
  PHONE_TOAST_CONTAINER_CLASS as PHONE_CONTAINER_CLASS,
  PHONE_TOAST_HEADER_CLEARANCE,
  PHONE_TOAST_TOP_VAR,
  watchPhoneToastPlacement,
} from "./phoneToastPlacement";

/** Class of the bottom-right container (placed by toastPlacement vars). */
const CONTAINER_CLASS = "fa-toasts";
const SAFE_AREA_PROBE_CLASS = "fa-toast-phone-safe-area";

const viewportWidth = () =>
  typeof window === "undefined" ? 0 : window.innerWidth || 0;

// ----------------------------------------------------------------------

export default function SnackbarProvider({ children, ...other }) {
  const notistackRef = useRef(null);
  const safeArea = useRef(null);

  // Keep a single centered stack on a phone; its top inset can move.
  const [anchorOrigin, setAnchorOrigin] = useState(() =>
    toastAnchorFor(viewportWidth()),
  );
  const phone = anchorOrigin.vertical === "top";

  useLayoutEffect(() => {
    if (phone) return watchPhoneToastPlacement(safeArea.current);
    return undefined;
  }, [phone]);

  useEffect(() => {
    const onResize = () => {
      syncToastPlacement();
      setAnchorOrigin(toastAnchorFor(viewportWidth()));
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // On a phone the centered stack moves to a band clear of controls, including
  // the ones in open overlays. A longer message can still expand with Show more.
  // Otherwise toasts sit bottom-right of the page content (`<main>`), placed by
  // toastPlacement.js: lifted over the selection / pending / verdict bars,
  // grid footers, the Falcon bubble and the run tray chip; moved left of an
  // open right drawer or dialog, or shown over it (above it, clear of its
  // buttons) when the room left beside it is under MIN_ROOM_PX. Placement
  // never hides a toast. At most 2, 4 s, identical messages deduplicated
  // (`notify` also replaces by key).
  // `disableWindowBlurListener`: the timer runs while the window is not
  // focused (it paused forever in an unfocused window before).
  return (
    <>
      <GlobalStyles
        styles={{
          ".notistack-SnackbarContainer .notistack-CollapseWrapper": {
            paddingTop: "4px !important",
            paddingBottom: "4px !important",
          },
          ".notistack-SnackbarContainer": {
            // Clear of the Ask AI button from the first frame
            // (--fa-fab-gutter: its height plus its bottom edge while it
            // shows), and of any bottom bar.
            marginBottom: `max(var(--fa-toast-offset, 0px), var(${TOAST_LIFT_VAR}, 0px), var(--fa-fab-gutter, 0px))`,
          },
          [`.${CONTAINER_CLASS}`]: {
            // Above drawers, dialogs and backdrops.
            zIndex: `${TOAST_Z_INDEX} !important`,
          },
          [`.${SAFE_AREA_PROBE_CLASS}`]: {
            position: "fixed",
            inset:
              "env(safe-area-inset-top, 0px) 0 env(safe-area-inset-bottom, 0px)",
            visibility: "hidden",
            pointerEvents: "none",
          },
          [`.${PHONE_CONTAINER_CLASS}`]: {
            zIndex: `${TOAST_Z_INDEX} !important`,
            top: `var(${PHONE_TOAST_TOP_VAR}, calc(env(safe-area-inset-top, 0px) + ${PHONE_TOAST_HEADER_CLEARANCE}px)) !important`,
            // A position transition would pass through the controls between bands.
            transition: "none !important",
            rowGap: "8px",
          },
          // Space the cards apart without an invisible hitbox at either end
          // of the stack, so it can fit into a gap as short as the card itself.
          [`.${PHONE_CONTAINER_CLASS}.notistack-SnackbarContainer .notistack-CollapseWrapper`]:
            {
              paddingTop: "0 !important",
              paddingBottom: "0 !important",
            },
          [`.${PHONE_CONTAINER_CLASS} .notistack-MuiContent`]: {
            "--fa-toast-lines": "2",
            minWidth: "0 !important",
            width: "100%",
            flexWrap: "nowrap !important",
            padding: "8px 8px 11px 12px !important",
          },
          [`@media (min-width: 600px)`]: {
            [`.${CONTAINER_CLASS}`]: {
              // The right inset is measured (the content's right edge
              // − 16 px, left of an open drawer / dialog, or inside one).
              right: `var(${TOAST_RIGHT_VAR}, 20px) !important`,
              // Never wider than the room left of an open drawer or
              // dialog, or than the drawer or dialog it shows over.
              maxWidth: `min(420px, calc(100vw - 32px), var(${TOAST_MAXW_VAR}, 420px))`,
            },
            // A toast's own 320 px minimum gives way to a narrower column.
            [`.${CONTAINER_CLASS} .notistack-MuiContent`]: {
              minWidth: `min(320px, var(${TOAST_MAXW_VAR}, 320px)) !important`,
            },
          },
          // A URL in a toast is one line with an ellipsis (the clipboard
          // holds all of it); the message box may shrink.
          [`.${CONTAINER_CLASS} #notistack-snackbar`]: {
            minWidth: 0,
            flex: "1 1 auto",
          },
          [`.${CONTAINER_CLASS} #notistack-snackbar > *`]: {
            minWidth: 0,
            maxWidth: "100%",
          },
          [`.${CONTAINER_CLASS} [data-toast-url], .${CONTAINER_CLASS} [data-testid="share-link-url"]`]:
            {
              whiteSpace: "nowrap !important",
              overflow: "hidden !important",
              textOverflow: "ellipsis",
              wordBreak: "normal !important",
              maxHeight: "none !important",
              maxWidth: "100%",
            },
          // The same on a phone, so the close button stays beside the text.
          [`.${PHONE_CONTAINER_CLASS} #notistack-snackbar`]: {
            minWidth: 0,
            flex: "1 1 auto",
          },
          [`.${PHONE_CONTAINER_CLASS} #notistack-snackbar > *`]: {
            minWidth: 0,
            maxWidth: "100%",
          },
          [`.${PHONE_CONTAINER_CLASS} [data-toast-url], .${PHONE_CONTAINER_CLASS} [data-testid="share-link-url"]`]:
            {
              whiteSpace: "nowrap !important",
              overflow: "hidden !important",
              textOverflow: "ellipsis",
              wordBreak: "normal !important",
              maxHeight: "none !important",
              maxWidth: "100%",
            },
        }}
      />
      {phone && (
        <div
          ref={safeArea}
          className={SAFE_AREA_PROBE_CLASS}
          aria-hidden="true"
        />
      )}
      <NotistackProvider
        ref={notistackRef}
        maxSnack={2}
        preventDuplicate
        disableWindowBlurListener
        autoHideDuration={SNACKBAR_AUTO_HIDE_MS}
        // Fade within the raised lane instead of moving through the launcher.
        TransitionComponent={Fade}
        variant="success"
        anchorOrigin={anchorOrigin}
        classes={{
          containerAnchorOriginBottomRight: CONTAINER_CLASS,
          containerAnchorOriginTopCenter: PHONE_CONTAINER_CLASS,
        }}
        iconVariant={{
          info: (
            <StyledIcon color="info">
              <Iconify icon="solar:info-circle-bold" width={20} />
            </StyledIcon>
          ),
          success: (
            <StyledIcon color="success">
              <Iconify icon="solar:check-circle-bold" width={20} />
            </StyledIcon>
          ),
          warning: (
            <StyledIcon color="warning">
              <Iconify icon="solar:danger-triangle-bold" width={20} />
            </StyledIcon>
          ),
          error: (
            <StyledIcon color="error">
              <Iconify icon="solar:danger-circle-bold" width={20} />
            </StyledIcon>
          ),
        }}
        Components={{
          default: ClampedContent,
          info: ClampedContent,
          success: ClampedContent,
          warning: ClampedContent,
          error: ClampedContent,
        }}
        action={(snackbarId) => (
          <IconButton
            size="small"
            aria-label="Dismiss notification"
            onClick={() => closeSnackbar(snackbarId)}
            sx={{
              p: 0.5,
              ml: 0.5,
              color: "text.secondary",
              "&:hover": {
                color: "text.primary",
                backgroundColor: "action.hover",
              },
            }}
          >
            <Iconify width={20} icon="solar:close-linear" />
          </IconButton>
        )}
        {...other}
      >
        {children}
      </NotistackProvider>
    </>
  );
}

SnackbarProvider.propTypes = {
  children: PropTypes.node,
};
