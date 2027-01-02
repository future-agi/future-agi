import SelectionBar from "src/components/selection-bar";
import { Alert, Box, Button, Typography } from "@mui/material";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import DeleteKnowledgeBase from "../DeleteKnowledgeBase/DeleteKnowledgeBase";
import PropTypes from "prop-types";
import { ProcessingStatusCell } from "./CellRenderer";
import { useRetryKnowledgeBaseFiles } from "src/api/knowledge-base/readiness";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router";
import { format } from "date-fns";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { useAuthContext } from "src/auth/hooks";
import { formatNumberWithCommas } from "src/sections/projects/UsersView/common";
import SvgColor from "src/components/svg-color";
import { DataTable, DataTablePagination } from "src/components/data-table";
import { RESPONSE_CODES } from "src/utils/constants";
import UseInEnvironmentDialog from "../UseInEnvironmentDialog";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

const getKnowledgeRows = (payload) =>
  payload?.table_data ?? payload?.tableData ?? [];

const getKnowledgeTotal = (payload) =>
  payload?.total_rows ?? payload?.totalRows ?? 0;

const KnowledgeBaseData = React.forwardRef(
  (
    { isVisible = true, setHasData, setShowHelp, setCreateKnowledgeBase },
    _ref,
  ) => {
    const navigate = useNavigate();
    const queryClient = useQueryClient();
    const { role } = useAuthContext();
    // A role not known yet holds nothing back: the server has the last word.
    const canWrite = role
      ? Boolean(RolePermission.KNOWLEDGE_BASE[PERMISSIONS.UPDATE][role])
      : true;
    const [selectedIds, setSelectedIds] = useState([]);
    const [deleteTargets, setDeleteTargets] = useState([]);
    const { mutate: retryKnowledgeBase, isPending: isRetryingKb } =
      useRetryKnowledgeBaseFiles({
        onSuccess: (res) => {
          enqueueSnackbar(
            res?.detail || "Re-indexing started for failed files.",
            { variant: "success" },
          );
          queryClient.invalidateQueries({ queryKey: ["knowledge-base"] });
        },
        onError: (err) => {
          const msg =
            typeof err?.result === "string"
              ? err.result
              : err?.message || "Failed to retry indexing.";
          enqueueSnackbar(msg, { variant: "error" });
        },
      });
    const handleRetryRow = useCallback(
      (rowData) => {
        if (!rowData?.id) return;
        retryKnowledgeBase({ kbId: rowData.id });
      },
      [retryKnowledgeBase],
    );
    const [searchQuery, setSearchQuery] = useState("");
    const [openDelete, setOpenDelete] = useState(false);
    const [openEnvironmentChooser, setOpenEnvironmentChooser] = useState(false);
    const [page, setPage] = useState(0);
    const [pageSize, setPageSize] = useState(25);

    const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);

    const { data, isLoading, error } = useQuery({
      queryKey: ["knowledge-base", page, pageSize, debouncedSearchQuery],
      queryFn: () =>
        axios.get(endpoints.knowledge.list, {
          params: {
            search: debouncedSearchQuery || "",
            page_number: page,
            page_size: pageSize,
          },
        }),
      select: (d) => d.data?.result,
      keepPreviousData: true,
      refetchInterval: 10000,
      retry: (failureCount, queryError) =>
        queryError?.statusCode === RESPONSE_CODES.PAYMENT_REQUIRED
          ? false
          : failureCount < 2,
      onSuccess: (result) => {
        const rows = getKnowledgeRows(result);
        const hasSearchQuery = !!debouncedSearchQuery;
        setHasData(rows.length > 0 || hasSearchQuery);
      },
    });

    const items = useMemo(() => getKnowledgeRows(data), [data]);
    const total = getKnowledgeTotal(data);
    const isEntitlementBlocked =
      error?.statusCode === RESPONSE_CODES.PAYMENT_REQUIRED &&
      error?.upgrade_required;
    const entitlementMessage =
      error?.message ||
      error?.detail ||
      error?.result ||
      "This feature requires an EE license key.";

    // Sync hasData on data changes (onSuccess may not fire with keepPreviousData)
    useEffect(() => {
      if (data !== undefined) {
        const rows = getKnowledgeRows(data);
        const hasSearchQuery = !!debouncedSearchQuery;
        setHasData(rows.length > 0 || hasSearchQuery);
      }
    }, [data, debouncedSearchQuery, setHasData]);

    useEffect(() => {
      if (isEntitlementBlocked) {
        setHasData(true);
      }
    }, [isEntitlementBlocked, setHasData]);

    // Own stable KB IDs end to end, including DataTable's controlled selection.
    // The checkboxes, count and delete payload all use these same current rows.
    const { selectedItems, rowSelection } = useMemo(() => {
      const ids = new Set(selectedIds);
      const nextRowSelection = {};
      const nextSelectedItems = items.filter((item) => {
        if (!ids.has(item.id)) return false;
        nextRowSelection[item.id] = true;
        return true;
      });
      return {
        selectedItems: nextSelectedItems,
        rowSelection: nextRowSelection,
      };
    }, [items, selectedIds]);

    // A refresh can remove selected KBs. Drop their IDs permanently and require
    // a new confirmation if the set being deleted has changed.
    useEffect(() => {
      if (selectedItems.length !== selectedIds.length) {
        setSelectedIds(selectedItems.map((item) => item.id));
        setOpenDelete(false);
      }
    }, [selectedItems, selectedIds.length]);

    const closeModal = useCallback(() => {
      setOpenDelete(false);
      setSelectedIds([]);
    }, []);

    const refreshGrid = useCallback(() => {
      queryClient.invalidateQueries({ queryKey: ["knowledge-base"] });
    }, [queryClient]);

    // Expose refreshGrid on the forwarded ref for parent compatibility
    React.useImperativeHandle(_ref, () => ({
      api: { refreshServerSide: refreshGrid },
    }));

    const handleRowSelectionChange = useCallback(
      (newSelection, selected) => {
        if (Array.isArray(selected)) {
          setSelectedIds(selected.map((item) => item.id));
          return;
        }
        setSelectedIds(
          items
            .filter((item) => Boolean(newSelection?.[item.id]))
            .map((item) => item.id),
        );
      },
      [items],
    );

    const columns = useMemo(
      () => [
        {
          id: "name",
          accessorKey: "name",
          header: "Title",
          meta: { flex: 1 },
          enableSorting: false,
          cell: ({ getValue }) => (
            <Typography variant="body2" noWrap sx={{ fontWeight: 500 }}>
              {getValue()}
            </Typography>
          ),
        },
        {
          id: "files_uploaded",
          accessorKey: "files_uploaded",
          header: "Files uploaded",
          meta: { flex: 1 },
          enableSorting: false,
          cell: ({ getValue }) => (
            <Typography variant="body2" sx={{ fontSize: 11 }}>
              {formatNumberWithCommas(getValue())}
            </Typography>
          ),
        },
        {
          id: "status",
          accessorKey: "status",
          header: "Status",
          meta: { flex: 1 },
          enableSorting: false,
          cell: ({ getValue, row }) => (
            <ProcessingStatusCell
              value={getValue()}
              data={row.original}
              onRetry={canWrite ? handleRetryRow : undefined}
              retrying={isRetryingKb}
            />
          ),
        },
        {
          id: "updated_at",
          accessorKey: "updated_at",
          header: "Updated",
          meta: { flex: 1 },
          enableSorting: false,
          cell: ({ getValue }) => {
            const val = getValue();
            if (!val) return null;
            try {
              return (
                <Typography variant="body2" sx={{ fontSize: 11 }}>
                  {format(new Date(val), "dd/MM/yyyy, h:mm aaa")}
                </Typography>
              );
            } catch {
              return null;
            }
          },
        },
        {
          id: "created_by",
          accessorKey: "created_by",
          header: "Created by",
          meta: { flex: 1 },
          enableSorting: false,
          cell: ({ getValue }) => (
            <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
              {getValue() || "-"}
            </Typography>
          ),
        },
      ],
      [canWrite, handleRetryRow, isRetryingKb],
    );

    const handleRowClick = useCallback(
      (row) => {
        if (row?.id) {
          navigate(`/dashboard/knowledge/${row.id}`);
        }
      },
      [navigate],
    );

    return (
      <Box
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          overflow: "hidden",
          minHeight: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            // On a phone the buttons take their own line below the search.
            flexWrap: "wrap",
            gap: 1,
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <FormSearchField
            size="small"
            placeholder="Search"
            sx={{
              minWidth: "250px",
              "& .MuiOutlinedInput-root": { height: "30px" },
            }}
            searchQuery={searchQuery}
            onChange={(e) => {
              closeModal();
              setSearchQuery(e.target.value);
              setPage(0);
            }}
          />
          <Box>
            {selectedItems.length > 0 ? (
              <SelectionBar
                count={selectedItems.length}
                onCancel={closeModal}
                actions={[
                  {
                    label: "Use in Environment",
                    icon: "solar:folder-with-files-linear",
                    disabled:
                      selectedItems.length !== 1 ||
                      selectedItems[0]?.status !== "Completed",
                    tooltip:
                      selectedItems.length !== 1
                        ? "Select exactly one Knowledge Base"
                        : selectedItems[0]?.status === "NotStarted"
                          ? "Add files to it first"
                          : selectedItems[0]?.status !== "Completed"
                            ? "Wait for processing to finish"
                            : "",
                    onClick: () => setOpenEnvironmentChooser(true),
                  },
                  {
                    label: "Delete",
                    icon: "solar:trash-bin-trash-linear",
                    disabled: !canWrite,
                    tooltip: canWrite
                      ? ""
                      : "Viewers can't delete knowledge bases. Ask a workspace admin for Member access.",
                    onClick: () => {
                      setDeleteTargets(
                        selectedItems.map((item) => ({ ...item })),
                      );
                      setOpenDelete(true);
                    },
                  },
                ]}
              />
            ) : (
              <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
                <Button
                  variant="outlined"
                  size="small"
                  sx={{
                    color: "text.primary",
                    borderColor: "divider",
                  }}
                  startIcon={
                    <SvgColor src="/assets/icons/ic_docs_single.svg" />
                  }
                  onClick={() => setShowHelp(true)}
                >
                  View Docs
                </Button>
                <ViewerLock
                  locked={!canWrite}
                  title="Viewers can't create knowledge bases. Ask a workspace admin for Member access."
                >
                  <Button
                    variant="contained"
                    color="primary"
                    disabled={isEntitlementBlocked || !canWrite}
                    onClick={() => setCreateKnowledgeBase(true)}
                  >
                    Create Knowledge Base
                  </Button>
                </ViewerLock>
              </Box>
            )}
          </Box>
        </Box>

        {isEntitlementBlocked && (
          <Alert severity="warning" sx={{ mb: 1 }}>
            {entitlementMessage}
          </Alert>
        )}

        {isVisible && (
          <DataTable
            columns={columns}
            data={items}
            isLoading={isLoading}
            rowCount={total}
            rowSelection={rowSelection}
            selectionScope={[page, pageSize, searchQuery, debouncedSearchQuery]}
            onRowSelectionChange={handleRowSelectionChange}
            onRowClick={handleRowClick}
            getRowId={(row) => row.id}
            enableSelection
            emptyMessage={
              isEntitlementBlocked
                ? "Knowledge Base requires an EE license key"
                : "No knowledge bases found"
            }
          />
        )}

        <DataTablePagination
          page={page}
          pageSize={pageSize}
          total={total}
          onPageChange={(newPage) => {
            closeModal();
            setPage(newPage);
          }}
          onPageSizeChange={(size) => {
            closeModal();
            setPageSize(size);
            setPage(0);
          }}
        />

        <DeleteKnowledgeBase
          open={openDelete}
          onClose={closeModal}
          refreshGrid={refreshGrid}
          selected={deleteTargets}
        />
        <UseInEnvironmentDialog
          open={openEnvironmentChooser}
          onClose={() => setOpenEnvironmentChooser(false)}
          selection={
            selectedItems[0]
              ? { kb_id: selectedItems[0].id, whole_collection: true }
              : undefined
          }
        />
      </Box>
    );
  },
);

export default KnowledgeBaseData;

KnowledgeBaseData.displayName = "KnowledgeBaseData";

KnowledgeBaseData.propTypes = {
  isVisible: PropTypes.bool,
  setHasData: PropTypes.func,
  setShowHelp: PropTypes.func,
  setCreateKnowledgeBase: PropTypes.func,
};
