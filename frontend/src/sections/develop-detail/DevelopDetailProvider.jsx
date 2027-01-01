import React, { useMemo, useRef, useCallback } from "react";
import { DevelopDetailContext } from "./Context/DevelopDetailContext";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import useProductionImportRefresh from "../common/AddData/useProductionImportRefresh";
import {
  datasetVersionsKey,
  parseVersionParam,
  versionByNumber,
} from "src/api/develop/dataset-versions";
import { rowViewKeys } from "src/api/develop/row-view";
import { withLiveGridApi } from "src/utils/gridApi";

const DevelopDetailProvider = ({ children }) => {
  const gridApi = useRef(null);
  const queryClient = useQueryClient();
  const { dataset } = useParams();
  const refetchTable = useRef(null);

  const setGridApi = useCallback((api) => {
    gridApi.current = api;
  }, []);

  const setRefetchTable = (refetchFunc) => {
    refetchTable.current = refetchFunc;
  };

  const refreshGrid = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["dataset-detail"] });
    queryClient.invalidateQueries({
      queryKey: ["dataset-detail-average", dataset],
    });
    if (dataset) {
      queryClient.invalidateQueries({ queryKey: rowViewKeys.all(dataset) });
    }
    // refetch() ignores `enabled: false`. Under a `?version=` link it would
    // read live rows, so it waits until the cached N1 list holds the version
    // (as versionedQueryOptions resolves it); resolving or unavailable skip.
    const asOfNumber = parseVersionParam(
      new URLSearchParams(window.location.search).get("version"),
    );
    const versions = queryClient.getQueryData(datasetVersionsKey(dataset))?.data
      ?.result?.versions;
    const liveRowsHeld =
      asOfNumber != null && !versionByNumber(versions, asOfNumber);
    if (!liveRowsHeld && typeof refetchTable?.current === "function") {
      refetchTable.current();
    }
    withLiveGridApi(gridApi.current, (api) => api.refreshServerSide());
  }, [queryClient, dataset]);

  // hook(F33): refresh only the destination of a completed Observe import.
  useProductionImportRefresh(refreshGrid);
  const contextValue = useMemo(
    () => ({
      gridApi,
      setGridApi,
      refreshGrid,
      setRefetchTable,
    }),
    [gridApi, setGridApi, refreshGrid],
  );

  return (
    <DevelopDetailContext.Provider value={contextValue}>
      {children}
    </DevelopDetailContext.Provider>
  );
};

DevelopDetailProvider.propTypes = {
  children: PropTypes.node,
};

export default DevelopDetailProvider;
