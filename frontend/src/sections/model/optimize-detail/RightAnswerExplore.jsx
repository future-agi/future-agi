import { useEffect, useMemo, useRef, useState } from "react";
import { Alert, Box, Button } from "@mui/material";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useParams } from "src/routes/hooks";
import axios, { endpoints } from "src/utils/axios";
import PropTypes from "prop-types";
import ErrorState from "src/components/error-state";
import { enqueueSnackbar } from "src/components/snackbar";
import {
  getInlineLoadErrorMessage,
  getSafeActionErrorMessage,
} from "src/utils/errorUtils";

import CustomizeColumnsModal from "../datasets/CustomizeColumnsModal";
import DatasetHeader from "../datasets/DatasetHeader";
import OptimizeDetailDrawer from "../optimize/OptimizeDetailDrawer";

import RightAnswerTable from "./RightAnswerTable";
import { LoadingScreen } from "src/components/loading-screen";

const RightAnswerExplore = ({ selectedOptimization }) => {
  const { id } = useParams();
  const optimizationId = selectedOptimization?.id;
  const isReady = Boolean(id && optimizationId);

  const datasetHeaderRef = useRef();
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const queryClient = useQueryClient();

  const [isCustomizeColumnOpen, setIsCustomizeColumnOpen] = useState(false);

  const [selectedRow, setSelectedRow] = useState(null);

  const {
    data: columns,
    error: columnsError,
    isError: isColumnsError,
    isFetching: isColumnsFetching,
    refetch: refetchColumns,
  } = useQuery({
    queryFn: ({ signal }) =>
      axios.get(endpoints.optimization.getRightAnsColumns(id, optimizationId), {
        signal,
      }),
    queryKey: ["right-answers-columns", id, optimizationId],
    enabled: isReady,
    meta: { errorHandled: true },
    select: (d) => d?.data?.columns,
  });

  const { mutate: updateColumnConfig, isPending: updatingColumnConfig } =
    useMutation({
      mutationFn: (d) =>
        axios.post(
          endpoints.optimization.updateRightAnsColumns(id, optimizationId),
          d,
        ),
      meta: { errorHandled: true },
      onSuccess: () => {
        if (isMountedRef.current) {
          setIsCustomizeColumnOpen(false);
        }
        // trackEvent(Events.optimizeDetailPageEditColumnComplete, {
        //   "Old Column List": context?.previousColumnConfig?.data?.columns,
        //   "New Column List": v?.columns,
        // });
      },
      onMutate: async (newData) => {
        const queryKey = ["right-answers-columns", id, optimizationId];
        await queryClient.cancelQueries({ queryKey });
        const previousColumnConfig = queryClient.getQueryData(queryKey);
        queryClient.setQueryData(queryKey, (old) =>
          old ? { ...old, data: { ...old.data, ...newData } } : old,
        );
        return { previousColumnConfig, queryKey };
      },
      onError: (err, _variables, context) => {
        if (context?.queryKey) {
          queryClient.setQueryData(
            context.queryKey,
            context.previousColumnConfig,
          );
        }
        enqueueSnackbar(
          getSafeActionErrorMessage(err, "Couldn't update columns. Try again."),
          { variant: "error" },
        );
      },
      onSettled: (_data, _error, _variables, context) => {
        const fallbackKey = ["right-answers-columns", id, optimizationId];
        queryClient.invalidateQueries({
          queryKey: context?.queryKey ?? fallbackKey,
        });
      },
    });

  const {
    data,
    error,
    fetchNextPage,
    hasNextPage,
    isError,
    isFetching,
    isFetchingNextPage,
    isFetchNextPageError,
    isPending,
    refetch,
  } = useInfiniteQuery({
    queryKey: ["right-answer-explore", id, optimizationId],
    queryFn: ({ pageParam, signal }) =>
      axios.post(
        endpoints.optimization.getOptimizeRightAnswer(id, optimizationId),
        {
          page: pageParam,
          limit: 15,
        },
        { signal },
      ),
    enabled: isReady,
    meta: { errorHandled: true },
    initialPageParam: 1,
    getNextPageParam: (page) =>
      page?.data?.next ? page.data.current_page + 1 : null,
  });

  const datasetData = useMemo(
    () => data?.pages?.flatMap((page) => page?.data?.results ?? []) ?? [],
    [data],
  );

  const handleFetchNextPage = () => {
    if (
      !hasNextPage ||
      isPending ||
      isFetchingNextPage ||
      isFetchNextPageError
    ) {
      return;
    }
    fetchNextPage();
  };

  // const { data: datasetOptions } = useGetMetricOptions(id);

  // const [filterOpen, setFilterOpen] = useState(false);

  // const addFilter = () => {
  //   setFilters((f) => [...f, defaultFilter()]);
  // };

  // const removeFilter = (idx) => {
  //   setFilters((f) => f.filter((_, id) => id !== idx));
  // };

  const onEditColumClick = () => {
    setIsCustomizeColumnOpen(true);
    // trackEvent(Events.optimizeDetailPageEditColumnStart);
  };

  const showLoading = isReady && isPending;
  const showInitialError = isReady && isError && datasetData.length === 0;
  const showRefetchError =
    isReady && isError && !isFetchNextPageError && datasetData.length > 0;
  const showNextPageError =
    isReady && isFetchNextPageError && datasetData.length > 0;
  const showColumnsError = isReady && isColumnsError;
  const disableEditColumns = !Array.isArray(columns);

  return (
    <>
      <DatasetHeader
        ref={datasetHeaderRef}
        // filterOpen={filterOpen}
        // setFilterOpen={setFilterOpen}
        onEditColumnClick={disableEditColumns ? undefined : onEditColumClick}
        // rightSection={renderRightSection()}
        // onSortClick={() => setSortOpen(true)}
      />
      <OptimizeDetailDrawer
        open={Boolean(selectedRow)}
        onClose={() => setSelectedRow(null)}
        selectedRow={selectedRow}
        columns={columns}
      />
      {isCustomizeColumnOpen ? (
        <CustomizeColumnsModal
          open={isCustomizeColumnOpen}
          onClose={() => setIsCustomizeColumnOpen(false)}
          columns={columns}
          onSaveClick={(cols) => {
            // @ts-ignore
            updateColumnConfig({ columns: cols });
          }}
          saveLoading={updatingColumnConfig}
        />
      ) : null}
      {showLoading ? <LoadingScreen compact /> : null}
      {showInitialError ? (
        <ErrorState
          role="alert"
          title="Couldn't load optimization rows"
          detail={getInlineLoadErrorMessage(
            error,
            "Couldn't load optimization rows. Try again in a moment.",
          )}
          onRetry={() => refetch()}
          retrying={isFetching}
        />
      ) : null}
      {showRefetchError ? (
        <Box sx={{ px: 2, pt: 1 }}>
          <Alert
            severity="error"
            action={
              <Button
                size="small"
                color="inherit"
                disabled={isFetching}
                onClick={() => refetch()}
              >
                {isFetching ? "Retrying…" : "Retry"}
              </Button>
            }
          >
            {getInlineLoadErrorMessage(
              error,
              "Couldn't refresh optimization rows. Try again in a moment.",
            )}
          </Alert>
        </Box>
      ) : null}
      {showColumnsError ? (
        <Box sx={{ px: 2, pt: 1 }}>
          <Alert
            severity="error"
            action={
              <Button
                size="small"
                color="inherit"
                disabled={isColumnsFetching}
                onClick={() => refetchColumns()}
              >
                {isColumnsFetching ? "Retrying…" : "Retry"}
              </Button>
            }
          >
            {getInlineLoadErrorMessage(
              columnsError,
              "Couldn't load columns. Try again in a moment.",
            )}
          </Alert>
        </Box>
      ) : null}
      {/* {!isLoading && !datasetData?.length && <DatasetNoData />} */}
      {showNextPageError ? (
        <Box sx={{ px: 2, py: 1 }}>
          <Alert
            severity="error"
            action={
              <Button
                size="small"
                color="inherit"
                disabled={isFetchingNextPage}
                onClick={() => fetchNextPage()}
              >
                {isFetchingNextPage ? "Retrying…" : "Retry"}
              </Button>
            }
          >
            {getInlineLoadErrorMessage(
              error,
              "Couldn't load more optimization rows. Try again in a moment.",
            )}
          </Alert>
        </Box>
      ) : null}
      {!showLoading && datasetData.length > 0 && (
        <RightAnswerTable
          datasetPointData={datasetData}
          isLoading={showLoading}
          fetchNextPage={handleFetchNextPage}
          isFetchingNextPage={isFetchingNextPage}
          columns={columns}
          setSelectedRow={setSelectedRow}
        />
      )}
    </>
  );
};

RightAnswerExplore.propTypes = {
  selectedOptimization: PropTypes.object,
};

export default RightAnswerExplore;
