import React from "react";
import { Box } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useParams } from "react-router";
import EvalDetailPage from "src/sections/evals/components/EvalDetailPage";
import { useEvalRequestClose } from "./evalDrawerContext";

const EvalDetail = () => {
  const { evalId } = useParams();
  const requestClose = useEvalRequestClose();

  // The page's "Evals List" breadcrumb goes straight to the list. Take that
  // click first, so unsaved changes are asked about.
  const handleClickCapture = (event) => {
    if (!requestClose) return;
    if (!event.target.closest?.(".MuiBreadcrumbs-root a")) return;
    event.preventDefault();
    event.stopPropagation();
    requestClose();
  };

  return (
    <>
      <Helmet>
        <title>Evaluation Detail</title>
      </Helmet>
      <Box
        onClickCapture={handleClickCapture}
        sx={{
          backgroundColor: "background.paper",
          height: "100%",
          flex: 1,
          minHeight: 0,
          p: 2,
          display: "flex",
          flexDirection: "column",
          overflow: "auto",
        }}
      >
        <EvalDetailPage key={evalId} />
      </Box>
    </>
  );
};

export default EvalDetail;
