import { Box, Button, useMediaQuery } from "@mui/material";
import PageHeader from "src/components/page-header";
import ListToolbar from "src/components/list-toolbar";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { ShowComponent } from "src/components/show";
import { useDebounce } from "src/hooks/use-debounce";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import axios, { endpoints } from "src/utils/axios";
import { fDateLocal } from "src/utils/format-time";
import { LocalDateTime } from "src/components/date-time/LocalDateTime";
import Iconify from "src/components/iconify";
import KeysEmptyState from "src/sections/keys/view/KeysEmptyState";
import { keyAccessLabel, keyKindLabel } from "src/sections/keys/view/keyScopes";
import { maskedKeyRows } from "src/sections/keys/view/personalKeys";
import {
  keyNameColumnWidth,
  MAX_KEY_NAME_WIDTH,
} from "src/sections/keys/view/keyNameColumnWidth";
import SecretKeyRenderer from "src/sections/keys/view/SecretKeyRenderer";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import CreateApiKey from "./CreateApiKey";
import CellRenderer from "./CellRenderer";
import ApiKeyCard, { API_KEY_CARD_HEIGHT } from "./ApiKeyCard";
import KeyStatusCell from "./KeyStatusCell";

const MIN_KEY_NAME_WIDTH = 220;
// Leave room for the full 18-character masked hint, including its identifying
// suffix and the grid's padding, after the fixed-width columns take their share.
const MIN_KEY_HINT_WIDTH = 150;

const defaultColDef = {
  lockVisible: true,
  sortable: true,
  filter: false,
  resizable: true,
  suppressHeaderMenuButton: true,
  suppressHeaderContextMenu: true,
};

// Below 640 px the table columns cut values to a few letters: each key is
// one card in a single full-width column, with no header row.
const cardColumnDefs = [
  {
    headerName: "API keys",
    colId: "card",
    field: "id",
    flex: 1,
    sortable: false,
    resizable: false,
    cellRenderer: ApiKeyCard,
    cellStyle: { padding: 0 },
  },
];

const ApiKeysLandingPage = () => {
  const { user } = useSafeAuthContext();
  const { currentOrganizationId } = useOrganization();
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.withColumnBorder);
  const stacked = useMediaQuery("(max-width:639.95px)");
  const [searchQuery, setSearchQuery] = useState("");
  const [hasData, setHasData] = useState(true);
  const gridRef = useRef(null);
  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);
  const [openCreateApiKey, setOpenCreateApiKey] = useState(false);

  useEffect(() => {
    setHasData(true);
  }, [user?.id, currentOrganizationId]);

  const dataSource = useMemo(
    () => ({
      getRows: async (params) => {
        const { request } = params;
        const pageSize = request.endRow - request.startRow;
        const pageNumber = Math.floor(request.startRow / pageSize);

        const [sort] = request.sortModel ?? [];

        try {
          // Every kind of key, as on the Keys page (dev-keys-view.jsx), which
          // is the page the settings address opens.
          const apiParams = {
            search: debouncedSearchQuery?.length ? debouncedSearchQuery : null,
            current_page_index: pageNumber,
            page_size: pageSize,
            ...(sort && { sort_field: sort.colId, sort_order: sort.sort }),
          };

          const { data } = await axios.get(endpoints.keys.getKeys, {
            params: apiParams,
          });

          if (!data?.status) {
            params.fail();
            return;
          }

          // Each row keeps the masked hints the list answer sent, so an Owner
          // can tell keys apart.
          const rows = maskedKeyRows(data?.result?.table ?? []);
          const totalRows =
            data?.result?.metadata?.total_rows ??
            data?.result?.metadata?.totalRows;
          if (pageNumber === 0 && rows.length === 0 && !debouncedSearchQuery) {
            setHasData(false);
          }

          params.success({
            rowData: rows,
            ...(Number.isFinite(totalRows) ? { rowCount: totalRows } : {}),
          });
        } catch (error) {
          params.fail();
        }
      },
      getRowId: (data) => data.id,
    }),
    [debouncedSearchQuery, user?.id, currentOrganizationId],
  );

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Key name",
        field: "key_name",
        width: MIN_KEY_NAME_WIDTH,
        minWidth: MIN_KEY_NAME_WIDTH,
        maxWidth: MAX_KEY_NAME_WIDTH,
        cellRenderer: CellRenderer,
      },
      {
        headerName: "API key",
        field: "api_key",
        flex: 1,
        minWidth: MIN_KEY_HINT_WIDTH,
        // Only the masked hint is known here, so the server cannot order by it.
        sortable: false,
        cellRenderer: (params) => <SecretKeyRenderer value={params.value} />,
      },
      {
        headerName: "Secret key",
        field: "secret_key",
        flex: 1,
        minWidth: MIN_KEY_HINT_WIDTH,
        sortable: false,
        cellRenderer: (params) => <SecretKeyRenderer value={params.value} />,
      },
      {
        // What the key may do: as chosen when a personal key was created, or
        // the kind of any other key.
        headerName: "Access",
        field: "scope",
        width: 150,
        sortable: false,
        cellRenderer: (params) =>
          keyKindLabel(params.data?.type) ?? keyAccessLabel(params.value),
      },
      {
        headerName: "Created by",
        field: "created_by",
        flex: 1,
        cellRenderer: CellRenderer,
      },
      {
        headerName: "Created at",
        field: "created_at",
        flex: 1,
        valueFormatter: (params) => fDateLocal(params.value),
        cellRenderer: (params) => (
          <LocalDateTime
            value={params.value}
            emptyText="No creation date recorded"
          />
        ),
      },
      {
        // The list answer carries each key's expires_at (null: no expiry).
        headerName: "Expires",
        field: "expires_at",
        flex: 1,
        // Most keys never expire, so an order by date says little here.
        sortable: false,
        cellRenderer: CellRenderer,
      },
      {
        // Active, Disabled or Expired at a glance, for every key.
        headerName: "Status",
        colId: "status",
        field: "enabled",
        width: 120,
        sortable: false,
        cellRenderer: KeyStatusCell,
      },
      {
        // Each row's button reads "Actions" and is named "Actions for
        // <key name>" for screen readers.
        headerName: "Actions",
        field: "id",
        width: 140,
        sortable: false,
        cellRenderer: CellRenderer,
        cellRendererParams: { showLabel: true },
      },
    ],
    [],
  );

  const resizeNameColumn = useCallback(({ api }) => {
    const column = api.getColumn("key_name");
    if (!column) return; // The phone grid has a single card column.

    const rows = [];
    api.forEachNode(({ data }) => {
      if (data) rows.push(data);
    });
    if (!rows.length) return; // Wait for the server block, including after refresh.

    const width = keyNameColumnWidth(rows, {
      minWidth: MIN_KEY_NAME_WIDTH,
      fontSize: 10,
    });
    if (width !== column.getActualWidth()) {
      api.setColumnWidths([{ key: column, newWidth: width }]);
    }
  }, []);

  const handleCreateClick = () => {
    setOpenCreateApiKey(true);
  };

  const refreshGrid = () => {
    if (gridRef.current) {
      gridRef.current.api.refreshServerSide({ purge: true });
    }
  };

  return (
    <Box
      sx={{ height: "100%", pb: 9, display: "flex", flexDirection: "column" }}
    >
      {/* On a wide screen this is one row; on a phone the description and the
          controls wrap onto their own rows, so nothing scrolls sideways. */}
      <Box
        data-testid="api-keys-header"
        sx={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 1.5,
        }}
      >
        <PageHeader
          title="API keys (SDK)"
          description="Create and manage SDK API keys to send traces and call Future AGI from your code. For LLM proxy keys, use Gateway API keys."
          sx={{ mb: 0, flex: "1 1 260px", minWidth: 0 }}
        />
        <ListToolbar
          data-testid="api-keys-controls"
          sx={{
            display: "flex",
            flexWrap: "wrap",
            justifyContent: "flex-end",
            alignItems: "center",
            gap: 1.5,
            flex: "1 1 100%",
            minWidth: 0,
          }}
        >
          <FormSearchField
            size="small"
            placeholder="Search"
            sx={{
              flex: "1 1 160px",
              minWidth: 0,
              maxWidth: "250px",
              "& .MuiOutlinedInput-root": { height: "30px" },
            }}
            autoFocus
            searchQuery={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
          />
          <Box sx={{ flex: 1 }} />
          <Button
            onClick={handleCreateClick}
            variant="contained"
            color="primary"
            startIcon={
              <Iconify
                width={14}
                icon="solar:add-linear"
                color="background.paper"
              />
            }
            sx={{
              typography: "s1",
              flexShrink: 0,
              whiteSpace: "nowrap",
            }}
          >
            Add API key
          </Button>
        </ListToolbar>
      </Box>
      <ShowComponent condition={hasData}>
        {/* Takes the height the header leaves, however many rows it wraps to. */}
        <Box
          className="ag-theme-quartz"
          style={{ flex: 1, minHeight: 0, paddingTop: "12px" }}
        >
          <AgGridReact
            key={`${user?.id}:${currentOrganizationId}:${stacked ? "cards" : "table"}`}
            ref={gridRef}
            {...(stacked
              ? { rowHeight: API_KEY_CARD_HEIGHT, headerHeight: 0 }
              : { rowHeight: 40 })}
            rowSelection="none"
            theme={agTheme}
            columnDefs={stacked ? cardColumnDefs : columnDefs}
            defaultColDef={defaultColDef}
            pagination={false}
            suppressServerSideFullWidthLoadingRow={true}
            serverSideInitialRowCount={5}
            cacheBlockSize={10}
            maxBlocksInCache={10}
            suppressRowClickSelection={true}
            suppressMultiSort={true}
            rowModelType="serverSide"
            serverSideDatasource={dataSource}
            onModelUpdated={resizeNameColumn}
            isApplyServerSideTransaction={() => true}
            getRowId={({ data }) => data.id}
          />
        </Box>
      </ShowComponent>
      <CreateApiKey
        open={openCreateApiKey}
        onClose={() => setOpenCreateApiKey(false)}
        refreshGrid={() => {
          refreshGrid();
          setHasData(true);
        }}
      />
      <ShowComponent condition={!hasData}>
        <KeysEmptyState onCreate={handleCreateClick} />
      </ShowComponent>
    </Box>
  );
};

export default function ScopedApiKeysPage() {
  const { user } = useSafeAuthContext();
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  return (
    <ApiKeysLandingPage
      key={`${user?.id}:${currentOrganizationId}:${currentWorkspaceId}`}
    />
  );
}
