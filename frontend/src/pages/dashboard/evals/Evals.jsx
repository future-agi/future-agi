import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Box, Button } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useLocation, useNavigate, useOutlet } from "react-router";
import EvalsListView from "src/sections/evals/components/EvalsListView";
import PageHeader from "src/components/page-header";
import { ConfirmDialog } from "src/components/custom-dialog";
import { EvalDrawerContext } from "./evalDrawerContext";

const Evals = () => {
  const outlet = useOutlet();
  const location = useLocation();
  const navigate = useNavigate();
  const normalizedPath = location.pathname.replace(/\/+$/, "");
  // Create and detail take the whole page; the list is not mounted behind them.
  const childPageOpen =
    Boolean(outlet) && normalizedPath !== "/dashboard/evaluations";
  const [isDirty, setIsDirty] = useState(false);
  const [confirmDiscardOpen, setConfirmDiscardOpen] = useState(false);

  useEffect(() => {
    if (!childPageOpen) {
      setIsDirty(false);
      setConfirmDiscardOpen(false);
    }
  }, [childPageOpen]);

  const leaveImmediately = useCallback(() => {
    setIsDirty(false);
    setConfirmDiscardOpen(false);
    navigate("/dashboard/evaluations");
  }, [navigate]);

  const requestLeave = useCallback(() => {
    if (isDirty) {
      setConfirmDiscardOpen(true);
      return;
    }
    leaveImmediately();
  }, [isDirty, leaveImmediately]);

  const handleKeepEditing = useCallback(() => {
    setConfirmDiscardOpen(false);
  }, []);

  const contextValue = useMemo(
    () => ({
      setDrawerDirty: setIsDirty,
      requestCloseDrawer: requestLeave,
    }),
    [requestLeave],
  );

  if (childPageOpen) {
    return (
      <>
        <Box
          data-testid="evaluation-full-page"
          sx={{
            backgroundColor: "background.paper",
            width: "100%",
            height: "100%",
            minWidth: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }}
        >
          <EvalDrawerContext.Provider value={contextValue}>
            {outlet}
          </EvalDrawerContext.Provider>
        </Box>

        <ConfirmDialog
          open={confirmDiscardOpen}
          onClose={handleKeepEditing}
          title="Discard unsaved changes?"
          content="You have unsaved changes to this evaluation. Discard them and leave this page?"
          action={
            <Button
              size="small"
              variant="contained"
              color="error"
              onClick={leaveImmediately}
            >
              Discard
            </Button>
          }
        />
      </>
    );
  }

  return (
    <>
      <Helmet>
        <title>Evaluations</title>
      </Helmet>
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
    </>
  );
};

export default Evals;
