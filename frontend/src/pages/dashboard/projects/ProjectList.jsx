import React from "react";
import { StockDensity } from "src/theme/stock-density";
import { Helmet } from "react-helmet-async";
import ExperimentListView from "src/sections/project/ExperimentListView";

const ProjectList = () => {
  return (
    <>
      <Helmet>
        <title>Project - Experiment</title>
      </Helmet>
      <StockDensity>
        <ExperimentListView />
      </StockDensity>
    </>
  );
};

export default ProjectList;
