import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import {
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import JsonBlock from "../components/JsonBlock";
import KeyValueList from "../components/KeyValueList";
import SectionTitle from "../components/SectionTitle";
import { GATEWAY_MONO } from "../../utils/fonts";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import StackedRowCards from "../../components/StackedRowCards";
import useCardLayout from "../../components/useCardLayout";
import { useMCPResources, useReadMCPResource } from "../hooks/useMCPConfig";
import { emptyListText } from "../utils";
import RuntimeNotice from "../runtimeNotice";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import AdminReadsOnly from "../components/AdminReadsOnly";

const ROW_HEIGHT = 40;

function extractErrorMessage(err, fallback) {
  return (
    err?.response?.data?.message ||
    err?.response?.data?.error ||
    err?.message ||
    fallback
  );
}

// The resources the org's MCP servers expose (resources/list through the
// gateway), on the FA grid, with an on-click resources/read preview drawer.
const ResourcesTab = ({ gatewayId, runtimeOff = false }) => {
  const { data, isLoading, isError, refetch } = useMCPResources(gatewayId, {
    enabled: !runtimeOff,
  });
  const readResource = useReadMCPResource();
  const { canEdit: canRead } = useGatewayAdmin();
  const cards = useCardLayout();
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState(null);

  const openResource = useCallback(
    (resource) => {
      setOpen(resource);
      readResource.reset();
      if (resource?.uri && gatewayId && !runtimeOff && canRead) {
        // Two servers can list the same URI; `ref` names this one.
        readResource.mutate({ gatewayId, uri: resource.ref || resource.uri });
      }
    },
    [gatewayId, readResource, runtimeOff, canRead],
  );

  const handleClose = useCallback(() => {
    setOpen(null);
    readResource.reset();
  }, [readResource]);

  const resources = useMemo(() => data || [], [data]);
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return resources;
    return resources.filter((r) =>
      [r.uri, r.name, r.description, r.server_id]
        .join(" ")
        .toLowerCase()
        .includes(q),
    );
  }, [resources, search]);

  const columnDefs = useMemo(
    () => [
      {
        headerName: "URI",
        colId: "uri",
        field: "uri",
        minWidth: 240,
        flex: 1.6,
      },
      {
        headerName: "Name",
        colId: "name",
        field: "name",
        valueFormatter: ({ value }) => value || "—",
        minWidth: 160,
      },
      {
        headerName: "Server",
        colId: "server",
        field: "server_id",
        minWidth: 140,
      },
      {
        headerName: "Type",
        colId: "type",
        field: "mimeType",
        valueFormatter: ({ value }) => value || "—",
        minWidth: 130,
      },
      {
        headerName: "Description",
        colId: "description",
        field: "description",
        valueFormatter: ({ value }) => value || "—",
        tooltipField: "description",
        minWidth: 200,
        flex: 1.4,
      },
    ],
    [],
  );

  if (isError && !runtimeOff) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="inbox"
        title={emptyListText(true, [], "resources")}
        description="Nothing is shown until the gateway answers."
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  }

  if (!runtimeOff && !isLoading && resources.length === 0) {
    return (
      <GatewayEmptyState
        icon="inbox"
        title="No resources"
        description="No MCP server lists a resource yet. Files and documents that servers expose show up here."
      />
    );
  }

  const readResult = readResource.data;
  const readError = readResource.isError
    ? extractErrorMessage(readResource.error, "Failed to read resource.")
    : readResult?.error || null;
  const contents = Array.isArray(readResult?.contents)
    ? readResult.contents
    : [];

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {runtimeOff && <RuntimeNotice />}
      <GatewayFilterBar
        search={search}
        onSearchChange={setSearch}
        searchPlaceholder="Search resources"
      />
      {!isLoading && shown.length === 0 ? (
        <GatewayEmptyState
          variant={search ? "no-results" : "no-data"}
          title="No resources in this view"
          description={
            runtimeOff && resources.length === 0
              ? "No previously loaded resources are available."
              : undefined
          }
          actionLabel="Clear search"
          onAction={search ? () => setSearch("") : undefined}
        />
      ) : cards && isLoading ? (
        <StackedCardsSkeleton />
      ) : cards ? (
        <StackedRowCards
          aria-label="Resources"
          rows={shown}
          getId={(row) => `${row.server_id}:${row.uri}`}
          onOpen={openResource}
          renderTitle={(row) => row.name || row.uri}
          // At most three meta lines: the URI, where it comes from, and
          // what it holds.
          renderMeta={(row) => [
            row.name ? row.uri : null,
            [
              row.server_id ? `Server: ${row.server_id}` : null,
              row.mimeType ? `Type: ${row.mimeType}` : null,
            ]
              .filter(Boolean)
              .join(" · ") || null,
            row.description,
          ]}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : shown}
          loading={isLoading}
          columnDefs={columnDefs}
          stateKey="gateway-mcp-resources"
          getRowId={(params) => `${params.data.server_id}:${params.data.uri}`}
          onRowClicked={(event) => openResource(event.data)}
          rowStyle={{ cursor: "pointer" }}
          height={Math.min(
            Math.max(ROW_HEIGHT * Math.max(shown.length, 3) + 42, 200),
            560,
          )}
        />
      )}

      <GatewayDetailDrawer
        open={Boolean(open)}
        onClose={handleClose}
        title={open?.name || open?.uri || ""}
        subtitle="MCP resource"
      >
        {open && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <KeyValueList
              rows={[
                { label: "URI", value: open.uri },
                { label: "Server", value: open.server_id || "—" },
                { label: "MIME type", value: open.mimeType || "—" },
                { label: "Description", value: open.description || "—" },
              ]}
            />
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
              }}
            >
              <SectionTitle title="Content" component="h3" />
              <Button
                size="small"
                variant="outlined"
                disabled={
                  runtimeOff || !canRead || readResource.isPending || !gatewayId
                }
                onClick={() =>
                  readResource.mutate({
                    gatewayId,
                    uri: open.ref || open.uri,
                  })
                }
              >
                {readResource.isPending ? "Reading…" : "Read resource"}
              </Button>
            </Box>
            {!canRead && <AdminReadsOnly />}
            {runtimeOff && (
              <Alert severity="info">
                Reading resource contents requires a connected MCP runtime.
              </Alert>
            )}
            {readResource.isPending && (
              <Skeleton
                variant="rounded"
                height={120}
                aria-label="Reading resource"
              />
            )}
            {readError && <Alert severity="error">{readError}</Alert>}
            {!readResource.isPending &&
              !readError &&
              readResult &&
              contents.length === 0 && (
                <Typography typography="s2" color="text.secondary">
                  The server returned no content entries for this resource.
                </Typography>
              )}
            {contents.map((item, idx) => (
              <Box
                key={`${item.uri || open.uri}-${idx}`}
                sx={{ display: "flex", flexDirection: "column", gap: 1 }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    flexWrap: "wrap",
                  }}
                >
                  <Typography typography="s2" sx={{ fontFamily: GATEWAY_MONO }}>
                    {item.uri || open.uri}
                  </Typography>
                  {item.mimeType && (
                    <GatewayStatusChip
                      tone="neutral"
                      label={item.mimeType}
                      showIcon={false}
                    />
                  )}
                </Box>
                {typeof item.text === "string" ? (
                  <JsonBlock
                    value={item.text}
                    maxHeight={400}
                    label="Resource content"
                  />
                ) : item.blob ? (
                  <Typography typography="s2" color="text.secondary">
                    Binary payload ({item.blob.length} base64 chars
                    {item.mimeType ? `, ${item.mimeType}` : ""}).
                  </Typography>
                ) : (
                  <Typography typography="s2" color="text.secondary">
                    Empty resource content.
                  </Typography>
                )}
              </Box>
            ))}
          </Box>
        )}
      </GatewayDetailDrawer>
    </Box>
  );
};

ResourcesTab.propTypes = {
  runtimeOff: PropTypes.bool,
  gatewayId: PropTypes.string,
};

export default ResourcesTab;
