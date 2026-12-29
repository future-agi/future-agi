import React from "react";
import { Box } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useParams } from "react-router";
import EvalDetailPage from "src/sections/evals/components/EvalDetailPage";

const EvalDetail = () => {
  const { evalId } = useParams();

  return (
    <>
      <Helmet>
        <title>Evaluation Detail</title>
      </Helmet>
      <Box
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
