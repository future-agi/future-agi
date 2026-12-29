import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";

import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";

import DataTablePagination from "src/components/data-table/DataTablePagination";

import ConfirmDialog from "../../components/ConfirmDialog";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { GatewayFilterBar } from "../../components/frame";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import useCardLayout from "../../components/useCardLayout";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { apiErrorMessage } from "../api";
import FilterSelect from "../components/FilterSelect";
import {
  REGISTRY_PREFILL_STATE,
  serverPrefillOf,
} from "../servers/registryPrefill";
import RegistryCards from "./RegistryCards";
import RegistryEntryDialog from "./RegistryEntryDialog";
import RegistryTable from "./RegistryTable";
import {
  EMPTY_FILTERS,
  MIRROR_READ_ONLY,
  REVIEW_STATUSES,
  SOURCES,
  filterEntries,
  offersUse,
  serverActionReason,
} from "./registryEntry";
import {
  REGISTRY_PAGE_SIZE,
  REGISTRY_PAGE_SIZES,
  useMCPRegistry,
  useRemoveRegistryEntry,
} from "./useMCPRegistry";

// The org's MCP server registry: servers it recommends to its teams. An Owner
// or Admin adds, edits and removes the org's own entries; every member reads the
// approved ones, and entries mirrored from the official registry are
// read-only for everyone. The list comes a page at a time; search and the
// filters narrow the page on screen. The registry is a catalog and no access
// rule: "Use this server" takes an approved entry to the Servers tab's add form,
// filled in, and a rejected one only loses that. The official registry is named
// where the page has an entry of it, as an install can have none.
// Why a member cannot change anything is the page frame's notice, said once
// above every tab, so the tab repeats no reason line of its own.
export default function RegistryTab() {
  const { canEdit } = useGatewayAdmin();
  const [, setSearchParams] = useSearchParams();
  const cards = useCardLayout();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(REGISTRY_PAGE_SIZE);
  const {
    data,
    isLoading,
    isError,
    error,
    refetch,
    isRefetching,
    isPlaceholderData,
  } = useMCPRegistry({ page, limit: pageSize });
  const remove = useRemoveRegistryEntry();
  // The dialog keeps its entry while it closes, so the title does not change
  // under the exit transition.
  const [dialog, setDialog] = useState({ open: false, entry: null });
  const [removing, setRemoving] = useState(null);
  const [filters, setFilters] = useState(EMPTY_FILTERS);

  // A page past the last (its last entry was removed, here or elsewhere):
  // the API answers 404, so step back a page until one answers.
  const pageGone = isError && page > 1 && error?.statusCode === 404;
  useEffect(() => {
    if (pageGone) setPage((current) => Math.max(1, current - 1));
  }, [pageGone]);

  const rows = useMemo(() => data?.rows || [], [data]);
  const mirrored = rows.some((entry) => entry.mirror);
  const shown = useMemo(() => filterEntries(rows, filters), [rows, filters]);
  const filtered = Boolean(filters.search || filters.status || filters.source);
  const setFilter = (key) => (value) =>
    setFilters((prev) => ({ ...prev, [key]: value }));
  const clearFilters = () => setFilters(EMPTY_FILTERS);

  const openAdd = () => {
    if (canEdit) setDialog({ open: true, entry: null });
  };
  const context = useMemo(
    () => ({
      canEdit,
      onEdit: (entry) => {
        if (canEdit) setDialog({ open: true, entry });
      },
      onRemove: (entry) => {
        if (canEdit) setRemoving(entry);
      },
      // The MCP page opens the tab named by ?tab= (tabs.js MCP_TAB_PARAM),
      // and the Servers tab opens its add dialog for ?add=1 with the entry
      // from the navigation state.
      onUse: (entry) => {
        if (!offersUse(entry) || serverActionReason(entry, canEdit)) return;
        setSearchParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.delete("hub");
            next.delete("sub");
            next.set("tab", "servers");
            next.set("add", "1");
            return next;
          },
          {
            replace: true,
            state: { [REGISTRY_PREFILL_STATE]: serverPrefillOf(entry) },
          },
        );
      },
    }),
    [canEdit, setSearchParams],
  );

  const confirmRemove = async () => {
    if (!canEdit || !removing || remove.isPending) return;
    const target = removing;
    try {
      await remove.mutateAsync(target.id);
      enqueueSnackbar(`Removed ${target.name}`, { variant: "success" });
    } catch (err) {
      enqueueSnackbar(apiErrorMessage(err, "The entry could not be removed."), {
        variant: "error",
      });
    }
    setRemoving(null);
  };

  const empty = !isLoading && !isError && (data?.count ?? 0) === 0;
  const count = data?.count ?? 0;
  const paged = !isError && count > REGISTRY_PAGE_SIZES[0];

  let body;
  if (pageGone) {
    body = cards ? <StackedCardsSkeleton /> : <ContentSkeleton rows={4} />;
  } else if (isError) {
    body = (
      <ErrorState
        title="The registry could not be loaded"
        detail={apiErrorMessage(error, "Try again in a moment.")}
        onRetry={() => refetch()}
        retrying={isRefetching}
      />
    );
  } else if (isLoading) {
    body = cards ? <StackedCardsSkeleton /> : <ContentSkeleton rows={4} />;
  } else if (empty) {
    body = (
      <EmptyState
        icon="solar:server-square-linear"
        title="No registry entries yet"
        description={
          canEdit
            ? "Add the MCP servers your organization recommends to its teams."
            : "The MCP servers your organization recommends to its teams show here once they are added."
        }
        action={
          canEdit ? (
            <Button variant="contained" color="primary" onClick={openAdd}>
              Add entry
            </Button>
          ) : undefined
        }
      />
    );
  } else if (shown.length === 0 && filtered) {
    body = (
      <EmptyState
        variant="no-results"
        icon="solar:magnifer-linear"
        title="No entries match"
        description={
          data?.totalPages > 1
            ? "Search and filters look through the entries on this page. Try another page or clear the filters."
            : "Try another search or clear the filters."
        }
        onClearFilters={clearFilters}
      />
    );
  } else if (cards) {
    body = <RegistryCards rows={shown} context={context} />;
  } else {
    body = <RegistryTable rows={shown} context={context} />;
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Typography typography="s2" color="text.secondary">
        {canEdit
          ? "MCP servers you recommend to your teams. This list blocks nothing: to block a server, use Gateway settings > Deny rules."
          : "MCP servers your organization recommends."}
        {canEdit && mirrored && ` ${MIRROR_READ_ONLY}`}
      </Typography>

      {/* The empty state carries the one Add entry of a first run. */}
      {!empty && !isError && (
        <GatewayFilterBar
          search={filters.search}
          onSearchChange={setFilter("search")}
          searchPlaceholder="Search entries"
          actions={
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
                onClick={openAdd}
                disabled={!canEdit}
              >
                Add entry
              </Button>
            </GatewayAdminOnly>
          }
        >
          <FilterSelect
            label="Status"
            value={filters.status}
            onChange={setFilter("status")}
            options={REVIEW_STATUSES}
            allLabel="All statuses"
          />
          {(mirrored || filters.source) && (
            <FilterSelect
              label="Source"
              value={filters.source}
              onChange={setFilter("source")}
              options={SOURCES}
              allLabel="All sources"
            />
          )}
        </GatewayFilterBar>
      )}

      {body}

      {!empty && !isError && !isLoading && filtered && shown.length > 0 && (
        <Typography typography="s2" color="text.secondary">
          {`${shown.length} of ${rows.length} ${rows.length === 1 ? "entry" : "entries"}${
            data?.totalPages > 1 ? " on this page" : ""
          }`}
        </Typography>
      )}

      {paged && (
        <DataTablePagination
          page={page - 1}
          pageSize={pageSize}
          total={count}
          pageSizeOptions={REGISTRY_PAGE_SIZES}
          onPageChange={(next) => setPage(next + 1)}
          onPageSizeChange={(size) => {
            setPageSize(size);
            setPage(1);
          }}
          disabled={isPlaceholderData}
          loading={isPlaceholderData}
        />
      )}

      {canEdit && (
        <RegistryEntryDialog
          open={dialog.open}
          entry={dialog.entry}
          onClose={() => setDialog((prev) => ({ ...prev, open: false }))}
        />
      )}
      <ConfirmDialog
        open={canEdit && Boolean(removing)}
        onClose={() => setRemoving(null)}
        onConfirm={confirmRemove}
        title="Remove registry entry?"
        message={
          removing
            ? `${removing.name} ${removing.version} is removed from your organization's registry. Teams no longer see it.`
            : ""
        }
        confirmLabel="Remove entry"
        confirmColor="error"
        isLoading={remove.isPending}
      />
    </Box>
  );
}

RegistryTab.propTypes = {
  gatewayId: PropTypes.string,
};
