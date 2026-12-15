import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Box, Button, Drawer } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useLocation, useNavigate, useOutlet } from "react-router";
import EvalsListView from "src/sections/evals/components/EvalsListView";
import PageHeader from "src/components/page-header";
import { ConfirmDialog } from "src/components/custom-dialog";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { EvalDrawerContext } from "./evalDrawerContext";

const Evals = () => {
  const outlet = useOutlet();
  const location = useLocation();
  const navigate = useNavigate();
  const normalizedPath = location.pathname.replace(/\/+$/, "");
  const drawerOpen =
    Boolean(outlet) && normalizedPath !== "/dashboard/evaluations";
  const covered = useDrawerCovered(drawerOpen);
  const [drawerDirty, setDrawerDirty] = useState(false);
  const [confirmDiscardOpen, setConfirmDiscardOpen] = useState(false);
  const [escapeSuppressedCount, setEscapeSuppressedCount] = useState(0);

  useEffect(() => {
    if (!drawerOpen) {
      setDrawerDirty(false);
      setConfirmDiscardOpen(false);
      setEscapeSuppressedCount(0);
    }
  }, [drawerOpen]);

  const registerEscapeSuppress = useCallback(() => {
    setEscapeSuppressedCount((count) => count + 1);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      setEscapeSuppressedCount((count) => Math.max(0, count - 1));
    };
  }, []);

  const closeImmediately = useCallback(() => {
    setDrawerDirty(false);
    setConfirmDiscardOpen(false);
    navigate("/dashboard/evaluations");
  }, [navigate]);

  const handleCloseDrawer = useCallback(() => {
    if (drawerDirty) {
      setConfirmDiscardOpen(true);
      return;
    }
    closeImmediately();
  }, [closeImmediately, drawerDirty]);

  const handleKeepEditing = useCallback(() => {
    setConfirmDiscardOpen(false);
  }, []);

  const drawerContextValue = useMemo(
    () => ({
      setDrawerDirty,
      requestCloseDrawer: handleCloseDrawer,
      registerEscapeSuppress,
    }),
    [handleCloseDrawer, registerEscapeSuppress],
  );

  return (
    <>
      {!drawerOpen && (
        <Helmet>
          <title>Evaluations</title>
        </Helmet>
      )}
      <Box
        sx={{
          backgroundColor: "background.paper",
          height: "100%",
          p: 2,
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          overflow: "hidden",
        }}
      >
        <PageHeader
          title="Evaluations"
          description="Create, test and reuse evals that score responses for accuracy, safety, tone and more."
          sx={{ mb: 0 }}
        />
        <EvalsListView />
      </Box>

      <Drawer
        anchor="right"
        open={drawerOpen}
        disableEscapeKeyDown={escapeSuppressedCount > 0}
        onClose={handleCloseDrawer}
        sx={coveredDrawerSx(covered)}
        PaperProps={{
          "data-testid": "evaluation-detail-drawer",
          sx: (theme) => ({
            width: { xs: "100vw", md: "min(1120px, 88vw)" },
            maxWidth: "100vw",
            height: "100vh",
            borderRadius: "0px !important",
            backgroundColor: "background.paper",
            boxShadow: theme.customShadows?.drawer || theme.shadows[16],
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }),
        }}
      >
        <EvalDrawerContext.Provider value={drawerContextValue}>
          {outlet}
        </EvalDrawerContext.Provider>
      </Drawer>

      <ConfirmDialog
        open={confirmDiscardOpen}
        onClose={handleKeepEditing}
        title="Discard unsaved changes?"
        content="You have unsaved changes to this evaluation. Discard them and close the drawer?"
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={closeImmediately}
          >
            Discard
          </Button>
        }
      />
    </>
  );
};

export default Evals;
