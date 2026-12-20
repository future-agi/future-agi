import React from "react";
import { StockDensity } from "src/theme/stock-density";
import { Helmet } from "react-helmet-async";
import ObserveListView from "src/sections/project/ObserveListView";

const ObserveList = () => {
  return (
    <>
      <Helmet>
        <title>Project - Observe</title>
      </Helmet>
      <StockDensity>
        <ObserveListView />
      </StockDensity>
    </>
  );
};

export default ObserveList;
