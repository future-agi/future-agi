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
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";
import { useFalconChange } from "src/sections/falcon-ai/helpers/falconChanges";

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

  // A cell that is being edited is finished before Falcon's change is shown.
  const waitingForEdit = useRef(false);
  const refreshAfterEdit = useCallback(() => {
    const api = gridApi.current;
    if (!isGridApiLive(api) || !api.getEditingCells?.()?.length) {
      refreshGrid();
      return;
    }
    if (waitingForEdit.current) return;
    waitingForEdit.current = true;
    const onStopped = () => {
      api.removeEventListener("cellEditingStopped", onStopped);
      waitingForEdit.current = false;
      // Tab goes on to the next cell: look again once it is open.
      setTimeout(refreshAfterEdit);
    };
    api.addEventListener("cellEditingStopped", onStopped);
  }, [refreshGrid]);
  useFalconChange(refreshAfterEdit);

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
