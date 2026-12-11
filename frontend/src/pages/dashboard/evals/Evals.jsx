import React, { useCallback } from "react";
import { Box, Drawer } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useLocation, useNavigate, useOutlet } from "react-router";
import EvalsListView from "src/sections/evals/components/EvalsListView";
import PageHeader from "src/components/page-header";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

const Evals = () => {
  const outlet = useOutlet();
  const location = useLocation();
  const navigate = useNavigate();
  const normalizedPath = location.pathname.replace(/\/+$/, "");
  const drawerOpen =
    Boolean(outlet) && normalizedPath !== "/dashboard/evaluations";
  const covered = useDrawerCovered(drawerOpen);

  const handleCloseDrawer = useCallback(() => {
    navigate("/dashboard/evaluations");
  }, [navigate]);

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
        {outlet}
      </Drawer>
    </>
  );
};

export default Evals;
