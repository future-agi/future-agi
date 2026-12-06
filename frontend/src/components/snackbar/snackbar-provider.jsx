import React from "react";
import { useRef } from "react";
import PropTypes from "prop-types";
import {
  closeSnackbar,
  SnackbarProvider as NotistackProvider,
} from "notistack";

import Fade from "@mui/material/Fade";
import GlobalStyles from "@mui/material/GlobalStyles";
import IconButton from "@mui/material/IconButton";

import Iconify from "../iconify";
import {
  StyledIcon,
  SNACKBAR_AUTO_HIDE_MS,
  SNACKBAR_BOTTOM_RIGHT_CLASS,
} from "./styles";
import ClampedContent from "./ClampedContent";

// ----------------------------------------------------------------------

export default function SnackbarProvider({ children, classes, ...other }) {
  const notistackRef = useRef(null);
  const mergedBottomRightClass = classes?.containerAnchorOriginBottomRight
    ? `${SNACKBAR_BOTTOM_RIGHT_CLASS} ${classes.containerAnchorOriginBottomRight}`
    : SNACKBAR_BOTTOM_RIGHT_CLASS;

  return (
    <>
      <GlobalStyles
        styles={(theme) => ({
          [`.notistack-SnackbarContainer.${SNACKBAR_BOTTOM_RIGHT_CLASS}`]: {
            maxWidth: "calc(100vw - 24px)",
            [theme.breakpoints.up("sm")]: {
              right: 68,
              maxWidth: "calc(100vw - 84px)",
            },
          },
        })}
      />
      <NotistackProvider
        ref={notistackRef}
        maxSnack={5}
        preventDuplicate
        autoHideDuration={SNACKBAR_AUTO_HIDE_MS}
        TransitionComponent={Fade}
        variant="success"
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        classes={{
          ...classes,
          containerAnchorOriginBottomRight: mergedBottomRightClass,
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
            aria-label="Close notification"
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
  classes: PropTypes.object,
};
