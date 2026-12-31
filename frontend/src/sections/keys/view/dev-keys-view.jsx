import { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { Box, Button, Typography, useMediaQuery } from "@mui/material";
import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import ContentSkeleton from "src/components/content-skeleton";
// Direct paths: the data-table barrel also re-exports VoiceCallsGrid.
import DataTable from "src/components/data-table/DataTable";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import PageHeader from "src/components/page-header";
import { useDebounce } from "src/hooks/use-debounce";
import { ROW_HEIGHT } from "src/theme/sizes";
import axios, { endpoints } from "src/utils/axios";
import { fDate } from "src/utils/format-time";
import lazyWithRetry from "src/utils/lazyWithRetry";
import {
  CellText,
  ExpiryCell,
  KeyStatusBadge,
  MaskedKey,
  TwoLines,
} from "../list/KeyCells";
import KeyCardList from "../list/KeyCardList";
import KeyRowMenu from "../list/KeyRowMenu";
import KeysToolbar from "../list/KeysToolbar";
import { isFiltered, keyListParams, NO_FILTERS } from "../list/keyFilters";
import { accessText, workspaceText } from "../list/keyText";

// Loads the first time it is opened, with its date picker.
const ConnectDialog = lazyWithRetry(() => import("../connect/ConnectDialog"));

const QUERY_KEY = "dev-keys";
const NO_ROWS = [];

const fetchKeys = async (params) => {
  const { data } = await axios.get(endpoints.keys.getKeys, { params });
  if (!data?.status) throw new Error("The key list could not be read");
  return data.result;
};

export default function DevKeysView() {
  const queryClient = useQueryClient();
  const phone = useMediaQuery("(max-width:639.95px)");
  const [filters, setFilters] = useState(NO_FILTERS);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [sorting, setSorting] = useState([{ id: "created_at", desc: true }]);
  const [dialogOpen, setDialogOpen] = useState(false);
  // Stays true after the first open so the dialog keeps its close transition.
  const [dialogMounted, setDialogMounted] = useState(false);

  // Only typing waits; clearing the search applies with the other filters.
  const debouncedSearch = useDebounce(filters.search, 300);
  const search = filters.search ? debouncedSearch : "";
  const params = keyListParams({
    filters: { ...filters, search },
    page,
    pageSize,
    sorting,
  });

  const { data, isError, isFetching, isPlaceholderData, refetch } = useQuery({
    queryKey: [QUERY_KEY, params],
    queryFn: () => fetchKeys(params),
    placeholderData: keepPreviousData,
    // The page shows the failure itself, with Retry.
    meta: { errorHandled: true },
  });

  const rows = data?.table ?? NO_ROWS;
  const total = data?.metadata?.total_rows ?? 0;
  // The filters this list can serve. One it does not offer is not shown.
  const options = data?.metadata?.filter_options;
  const showWorkspace = Boolean(options?.workspace);
  const filtered = isFiltered(filters);
  const settled = Boolean(data) && !isPlaceholderData;
  const noKeysYet = settled && total === 0 && !filtered && !search;

  // Deleting the last key of the last page leaves that page empty.
  useEffect(() => {
    if (settled && page > 0 && rows.length === 0)
      setPage(Math.max(0, Math.ceil(total / pageSize) - 1));
  }, [settled, page, rows.length, total, pageSize]);

  const handleFilters = useCallback((change) => {
    setFilters((prev) => ({ ...prev, ...change }));
    setPage(0);
  }, []);

  const handleSorting = useCallback((next) => {
    setSorting(next);
    setPage(0);
  }, []);

  const handleCreate = () => {
    setDialogMounted(true);
    setDialogOpen(true);
  };

  const refresh = useCallback(
    () => queryClient.invalidateQueries({ queryKey: [QUERY_KEY] }),
    [queryClient],
  );

  const columns = useMemo(
    () =>
      [
        {
          id: "key_name",
          accessorKey: "key_name",
          header: "Key",
          meta: { flex: 1.6 },
          minSize: 200,
          cell: ({ row }) => (
            <TwoLines title={row.original.key_name} strong>
              <MaskedKey value={row.original.api_key} />
            </TwoLines>
          ),
        },
        {
          id: "scope",
          accessorKey: "scope",
          header: "Access",
          meta: { flex: 1 },
          minSize: 130,
          enableSorting: false,
          cell: ({ row }) => <CellText>{accessText(row.original)}</CellText>,
        },
        showWorkspace && {
          id: "workspace",
          accessorKey: "workspace",
          header: "Workspace",
          meta: { flex: 1 },
          minSize: 120,
          enableSorting: false,
          cell: ({ row }) => <CellText>{workspaceText(row.original)}</CellText>,
        },
        {
          id: "created_at",
          accessorKey: "created_at",
          header: "Created",
          meta: { flex: 1 },
          minSize: 130,
          cell: ({ row }) => (
            <TwoLines title={row.original.created_by ?? "—"}>
              <Typography
                variant="s1"
                noWrap
                sx={{ display: "block", color: "text.tertiary" }}
              >
                {fDate(row.original.created_at)}
              </Typography>
            </TwoLines>
          ),
        },
        {
          id: "expires_at",
          accessorKey: "expires_at",
          header: "Expires",
          size: 120,
          cell: ({ row }) => <ExpiryCell row={row.original} />,
        },
        {
          id: "status",
          accessorKey: "enabled",
          header: "Status",
          size: 110,
          enableSorting: false,
          cell: ({ row }) => <KeyStatusBadge row={row.original} />,
        },
        {
          id: "actions",
          accessorKey: "id",
          header: "",
          size: 56,
          enableSorting: false,
          cell: ({ row }) => (
            <KeyRowMenu row={row.original} onChanged={refresh} />
          ),
        },
      ].filter(Boolean),
    [refresh, showWorkspace],
  );

  const noResults = (
    <EmptyState
      variant="no-results"
      icon="solar:magnifer-linear"
      title="No keys match these filters"
      onClearFilters={() => handleFilters(NO_FILTERS)}
    />
  );

  const renderList = () => {
    if (isError && !data)
      return (
        <ErrorState
          title="Couldn't load keys"
          detail="Your keys still work. Try loading the list again."
          onRetry={refetch}
          retrying={isFetching}
        />
      );
    if (phone) {
      if (!data) return <ContentSkeleton variant="rows" />;
      if (rows.length === 0) return noResults;
      return <KeyCardList rows={rows} onChanged={refresh} />;
    }
    return (
      <DataTable
        ariaLabel="Keys"
        columns={columns}
        data={rows}
        isLoading={!data || isPlaceholderData}
        rowCount={total}
        sorting={sorting}
        onSortingChange={handleSorting}
        getRowId={(row) => row.id}
        rowHeight={ROW_HEIGHT.twoLine}
        emptyContent={noResults}
      />
    );
  };

  return (
    <Box
      sx={{
        height: 1,
        minHeight: 0,
        p: 2,
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <PageHeader
        title="Keys"
        description="Create and manage API keys to send traces and call Future AGI from your code."
        sx={{ mb: 0 }}
      />
      {noKeysYet ? (
        <EmptyState
          icon="solar:key-square-linear"
          title="No API keys yet"
          description="An API key lets your code send traces and call Future AGI."
          action={
            <Button variant="contained" color="primary" onClick={handleCreate}>
              Create API key
            </Button>
          }
        />
      ) : (
        <>
          <KeysToolbar
            filters={filters}
            onChange={handleFilters}
            creators={options?.created_by}
            statuses={options?.status}
            workspaces={options?.workspace}
            onCreate={handleCreate}
            compact={phone}
          />
          {renderList()}
          {total > 0 && (
            <DataTablePagination
              page={page}
              pageSize={pageSize}
              total={total}
              onPageChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(0);
              }}
            />
          )}
        </>
      )}
      {dialogMounted && (
        <Suspense fallback={null}>
          <ConnectDialog
            open={dialogOpen}
            onClose={() => setDialogOpen(false)}
            onCreated={refresh}
          />
        </Suspense>
      )}
    </Box>
  );
}
