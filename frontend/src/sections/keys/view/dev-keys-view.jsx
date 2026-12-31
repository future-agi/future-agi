import { Box, Avatar, Typography, useMediaQuery } from "@mui/material";
import React, { Suspense, useCallback, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import PageHeader from "src/components/page-header";
import ApiKeyBar from "./ApiKeyBar";
// Direct paths: the data-table barrel also re-exports VoiceCallsGrid.
import DataTable from "src/components/data-table/DataTable";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import Iconify from "src/components/iconify";
import Image from "src/components/image";
import lazyWithRetry from "src/utils/lazyWithRetry";
import ActionMenu from "./ActionMenu";
import SecretKeyRenderer from "./SecretKeyRenderer";
import KeyAccessChip from "./KeyAccessChip";
import KeyCards from "./KeyCards";
import KeyExpiryStatus, { KeyStatusChip } from "./KeyExpiryStatus";
import { DEFAULT_KEY_ACCESS, keyAccessLabel, keyKindLabel } from "./keyScopes";
import stringAvatar from "src/utils/stringAvatar";
import { ROW_HEIGHT } from "src/theme/sizes";

// The create dialog (and its date picker) loads the first time it is opened,
// so it is not part of the Keys page's first load.
const CreateApiKey = lazyWithRetry(() => import("./CreateApiKey"));

export default function DevKeysView() {
  const queryClient = useQueryClient();
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [sorting, setSorting] = useState([{ id: "created_at", desc: true }]);
  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);
  const [openCreateApiKey, setOpenCreateApiKey] = useState(false);
  // Stays true after the first open so the dialog keeps its close transition.
  const [createApiKeyMounted, setCreateApiKeyMounted] = useState(false);
  // The columns do not fit below this width (as in Settings > Developer).
  const phone = useMediaQuery("(max-width:639.95px)");

  const handleSearchQueryChange = useCallback((value) => {
    setSearchQuery(value);
    setPage(0);
  }, []);

  const handleCreateClick = useCallback(() => {
    setCreateApiKeyMounted(true);
    setOpenCreateApiKey(true);
  }, []);

  const sortBy = sorting[0]?.id || "created_at";
  const sortOrder = sorting[0]?.desc ? "desc" : "asc";

  const { data, isLoading } = useQuery({
    queryKey: [
      "dev-keys",
      page,
      pageSize,
      debouncedSearchQuery,
      sortBy,
      sortOrder,
    ],
    queryFn: () =>
      axios.get(endpoints.keys.getKeys, {
        params: {
          search: debouncedSearchQuery || null,
          current_page_index: page,
          page_size: pageSize,
          sort_field: sortBy,
          sort_order: sortOrder,
        },
      }),
    select: (d) => d.data,
    keepPreviousData: true,
  });

  const rows = useMemo(
    () => (data?.status ? data?.result?.table : []) ?? [],
    [data],
  );
  const total =
    data?.result?.metadata?.totalRows ??
    data?.result?.metadata?.total_rows ??
    0;
  const hasData = rows.length > 0 || !!debouncedSearchQuery || isLoading;

  const handleRefresh = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["dev-keys"] });
  }, [queryClient]);

  const columns = useMemo(
    () => [
      {
        id: "key_name",
        accessorKey: "key_name",
        header: "Key Name",
        minSize: 220,
        meta: { flex: 1.6 },
        cell: ({ getValue, row }) => {
          const name = getValue();
          return (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                minWidth: 0,
                width: "100%",
              }}
            >
              <Typography
                variant="body2"
                noWrap
                title={name || undefined}
                sx={{ fontSize: 11, minWidth: 0, flex: "0 1 auto" }}
              >
                {name}
              </Typography>
              <KeyStatusChip row={row.original} />
            </Box>
          );
        },
      },
      {
        id: "access",
        accessorKey: "scope",
        header: "Access",
        size: 170,
        enableSorting: false,
        cell: ({ row }) => {
          const { scope, type } = row.original;
          const kind = keyKindLabel(type);
          if (!kind && (!scope || scope === DEFAULT_KEY_ACCESS)) {
            return (
              <Typography
                variant="body2"
                noWrap
                sx={{ fontSize: 11, color: "text.secondary" }}
              >
                {keyAccessLabel(scope)}
              </Typography>
            );
          }
          return <KeyAccessChip scope={scope} type={type} sx={{ ml: 0 }} />;
        },
      },
      {
        id: "api_key",
        accessorKey: "api_key",
        header: "API Key",
        minSize: 145,
        meta: { flex: 1 },
        enableSorting: false,
        cell: ({ getValue }) => <SecretKeyRenderer value={getValue()} />,
      },
      {
        id: "secret_key",
        accessorKey: "secret_key",
        header: "Secret Key",
        minSize: 120,
        meta: { flex: 1 },
        enableSorting: false,
        // The API Key cell already takes focus for the same tooltip.
        cell: ({ getValue }) => (
          <SecretKeyRenderer value={getValue()} focusable={false} />
        ),
      },
      {
        id: "created_by",
        accessorKey: "created_by",
        header: "Created By",
        minSize: 130,
        meta: { flex: 1 },
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val) return "-";
          return (
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Avatar
                variant="rounded"
                {...stringAvatar(val)}
                sx={{
                  width: 24,
                  height: 24,
                }}
              />
              <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
                {val}
              </Typography>
            </Box>
          );
        },
      },
      {
        id: "created_at",
        accessorKey: "created_at",
        header: "Created at",
        size: 115,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val) return "";
          const date = new Date(val);
          if (isNaN(date.getTime())) return "";
          return (
            <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
              {format(date, "MM-dd-yyyy")}
            </Typography>
          );
        },
      },
      {
        id: "expires_at",
        accessorKey: "expires_at",
        header: "Expires",
        size: 115,
        cell: ({ row }) => <KeyExpiryStatus row={row.original} />,
      },
      {
        id: "actions",
        accessorKey: "id",
        header: "Actions",
        size: 120,
        enableSorting: false,
        cell: ({ row }) => (
          <ActionMenu data={row.original} onRefresh={handleRefresh} />
        ),
      },
    ],
    [handleRefresh],
  );

  return (
    <Box
      sx={{
        backgroundColor: "background.paper",
        height: "100%",
        padding: 2,
        display: "flex",
        flexDirection: "column",
        gap: 2,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      <PageHeader
        title="Keys"
        description="Create and manage API keys to send traces and call Future AGI from your code."
        sx={{ mb: 0 }}
      />
      <ApiKeyBar
        searchQuery={searchQuery}
        setSearchQuery={handleSearchQueryChange}
        handleCreateClick={handleCreateClick}
      />
      {hasData ? (
        <>
          {phone ? (
            <KeyCards
              rows={rows}
              isLoading={isLoading}
              onRefresh={handleRefresh}
            />
          ) : (
            <DataTable
              columns={columns}
              data={rows}
              isLoading={isLoading}
              rowCount={total}
              sorting={sorting}
              onSortingChange={setSorting}
              getRowId={(row) => row.id}
              rowHeight={ROW_HEIGHT.default}
              emptyMessage="No keys found"
            />
          )}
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
        </>
      ) : (
        <Box
          display="flex"
          flexDirection="column"
          justifyContent="center"
          alignItems="center"
          gap={2}
          height="100%"
        >
          <Box
            sx={{
              width: 56,
              height: 56,
              borderRadius: 1.5,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              color: "text.secondary",
            }}
          >
            <Iconify icon="solar:key-square-linear" width={25} />
          </Box>
          <Box
            display="flex"
            flexDirection="column"
            gap="4px"
            textAlign="center"
          >
            <Typography
              typography="m3"
              fontWeight="fontWeightMedium"
              color="text.primary"
            >
              No API keys added yet
            </Typography>
            <Typography
              typography="s1"
              fontWeight="fontWeightRegular"
              color="text.secondary"
            >
              Click + Create API key to create and manage your API key
            </Typography>
          </Box>
        </Box>
      )}
      {createApiKeyMounted && (
        <Suspense fallback={null}>
          <CreateApiKey
            open={openCreateApiKey}
            onClose={() => setOpenCreateApiKey(false)}
            refreshGrid={() => handleRefresh()}
          />
        </Suspense>
      )}
    </Box>
  );
}
