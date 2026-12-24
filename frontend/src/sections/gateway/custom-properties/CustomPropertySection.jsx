import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import ListItemIcon from "@mui/material/ListItemIcon";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
} from "../components/frame";
import ConfirmDialog from "../components/ConfirmDialog";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { CopyButton, SettingsPanel } from "../settings/ui";
import EventTime from "../components/EventTime";
import CreateEditPropertyDialog from "./CreateEditPropertyDialog";
import TestMetadataDialog from "./TestMetadataDialog";
import {
  hasStoredDefault,
  RULES_CHECKED_BY_VALIDATE_API,
} from "./customPropertyForm";
import {
  useCreateCustomProperty,
  useCustomProperties,
  useDeleteCustomProperty,
  useUpdateCustomProperty,
} from "./hooks/useCustomProperties";
import { reservedReason, sendSnippet } from "./reservedNames";
import { GATEWAY_MONO } from "../utils/fonts";
import {
  EVENT_TIME_CELL_STYLE,
  EVENT_TIME_COLUMN_MIN_WIDTH,
} from "../utils/eventTime";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import CustomPropertyCards from "./CustomPropertyCards";

const ROW_HEIGHT = 52;

const TYPE_LABEL = {
  string: "Text",
  number: "Number",
  boolean: "Boolean",
  enum: "One of a list",
};

// Required and Allowed values: checked when metadata is tested.
const hasRules = (p) =>
  Boolean(p.required) || (p.allowed_values || []).length > 0;

const Cell = ({ children }) => (
  <Box sx={{ display: "flex", alignItems: "center", height: 1, minWidth: 0 }}>
    {children}
  </Box>
);
Cell.propTypes = { children: PropTypes.node };

function NameCell({ data }) {
  const reserved = reservedReason(data.name);
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      sx={{ height: 1, minWidth: 0 }}
    >
      <Box sx={{ lineHeight: 1.2, minWidth: 0 }}>
        <Typography typography="s1" noWrap sx={{ fontFamily: GATEWAY_MONO }}>
          {data.name}
        </Typography>
        {data.description && (
          <Typography
            typography="s3"
            color="text.secondary"
            noWrap
            title={data.description}
          >
            {data.description}
          </Typography>
        )}
      </Box>
      {reserved && (
        <Tooltip title={reserved}>
          <Box sx={{ flexShrink: 0 }}>
            <GatewayStatusChip tone="warning" label="Not recorded" />
          </Box>
        </Tooltip>
      )}
    </Stack>
  );
}
NameCell.propTypes = { data: PropTypes.object };

function AllowedCell({ value }) {
  const list = value || [];
  if (!list.length) {
    return (
      <Cell>
        <Typography typography="s2" color="text.disabled">
          Any
        </Typography>
      </Cell>
    );
  }
  return (
    <Stack
      direction="row"
      gap={0.5}
      alignItems="center"
      sx={{ height: 1, overflow: "hidden" }}
      title={list.join(", ")}
    >
      {list.slice(0, 3).map((v, index, shown) => (
        <Box
          key={String(v)}
          component="span"
          sx={{
            px: 0.75,
            py: 0.125,
            borderRadius: 0.5,
            border: 1,
            borderColor: "divider",
            typography: "s3",
            whiteSpace: "nowrap",
            // Long values give way (the last shown one first), so the +N
            // count stays whole.
            minWidth: 0,
            flexShrink: index === shown.length - 1 ? 100 : 1,
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {String(v)}
        </Box>
      ))}
      {list.length > 3 && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ flexShrink: 0 }}
        >
          +{list.length - 3}
        </Typography>
      )}
    </Stack>
  );
}
AllowedCell.propTypes = { value: PropTypes.array };

function RowActions({ data, context }) {
  // Edit and Delete are gateway writes: Owner or Admin only.
  const allowed = Boolean(context.canEdit);
  const [anchor, setAnchor] = useState(null);
  const run = (onClick) => {
    setAnchor(null);
    onClick(data);
  };
  const trigger = (
    <IconButton
      size="small"
      aria-label={`Actions for ${data.name}`}
      aria-haspopup="menu"
      onClick={(event) => setAnchor(event.currentTarget)}
      disabled={!allowed}
    >
      <Iconify icon="solar:menu-dots-bold" width={16} />
    </IconButton>
  );
  return (
    <Stack direction="row" alignItems="center" sx={{ height: 1 }}>
      {allowed ? (
        trigger
      ) : (
        <GatewayAdminOnly allowed={false}>{trigger}</GatewayAdminOnly>
      )}
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
      >
        <MenuItem onClick={() => run(context.onEdit)}>
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={16} />
          </ListItemIcon>
          Edit
        </MenuItem>
        <MenuItem onClick={() => run(context.onDelete)}>
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={16} />
          </ListItemIcon>
          Delete
        </MenuItem>
      </Menu>
    </Stack>
  );
}
RowActions.propTypes = { data: PropTypes.object, context: PropTypes.object };

const COLUMNS = [
  {
    field: "name",
    headerName: "Property",
    minWidth: 220,
    flex: 1.5,
    cellRenderer: NameCell,
  },
  {
    field: "property_type",
    headerName: "Type",
    minWidth: 110,
    flex: 0.6,
    valueFormatter: ({ value }) => TYPE_LABEL[value] || value,
  },
  {
    field: "required",
    headerName: "Required",
    // A boolean column would render as a checkbox; this one is a word.
    cellDataType: "text",
    minWidth: 144,
    flex: 0.5,
    valueFormatter: ({ value }) => (value ? "Required" : "Optional"),
  },
  {
    field: "allowed_values",
    headerName: "Allowed values",
    minWidth: 200,
    flex: 1.3,
    sortable: false,
    cellRenderer: AllowedCell,
  },
  // A Default has no reader anywhere: the column is there only when
  // a property still has one stored, and says it is not applied.
  {
    colId: "stored_default",
    field: "default_value",
    headerName: "Stored default (not applied)",
    minWidth: 200,
    flex: 0.8,
    valueFormatter: ({ value }) =>
      value === null || value === undefined ? "—" : String(value),
  },
  {
    field: "created_at",
    headerName: "Added",
    minWidth: EVENT_TIME_COLUMN_MIN_WIDTH,
    flex: 0.6,
    // "Oct 20, 2025, 08:15 AM" breaks over two lines, never an ellipsis.
    cellStyle: EVENT_TIME_CELL_STYLE,
    cellRenderer: ({ value }) => <EventTime value={value} />,
    valueGetter: ({ data }) => data?.created_at,
  },
  {
    colId: "actions",
    headerName: "",
    width: 56,
    minWidth: 56,
    maxWidth: 56,
    sortable: false,
    resizable: false,
    cellRenderer: RowActions,
  },
];

function CodeLine({ label, code }) {
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 0.5 }}
      >
        <Typography typography="s2" color="text.secondary">
          {label}
        </Typography>
        <CopyButton text={code} label={`Copy ${label.toLowerCase()}`} />
      </Stack>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 1.5,
          borderRadius: 1,
          border: 1,
          borderColor: "divider",
          bgcolor: "background.neutral",
          typography: "s2",
          fontFamily: GATEWAY_MONO,
          overflowX: "auto",
          whiteSpace: "pre",
        }}
      >
        {code}
      </Box>
    </Box>
  );
}
CodeLine.propTypes = {
  label: PropTypes.string.isRequired,
  code: PropTypes.string.isRequired,
};

function matches(property, query) {
  if (!query) return true;
  const q = query.toLowerCase();
  return (
    property.name?.toLowerCase().includes(q) ||
    property.description?.toLowerCase().includes(q)
  );
}

// Only a request that never got an answer is the connection's fault; a
// server refusal or failure gets a sentence that does not blame the network.
function loadErrorSentence(err) {
  const status = err?.statusCode ?? err?.response?.status;
  if (status === 403) return "You don't have access to custom properties.";
  if (status) return "The list didn't load. Try again.";
  const transport = ["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"];
  if (transport.includes(err?.transportCode ?? err?.code)) {
    return "Check your connection, then try again.";
  }
  if (err?.message === "Network Error") {
    return "Check your connection, then try again.";
  }
  return "The list didn't load. Try again.";
}

export default function CustomPropertySection() {
  // Declaring, editing and deleting a property are gateway writes: Owner or
  // Admin only, as on Providers, API keys and Budgets.
  const { canEdit } = useGatewayAdmin();
  const [search, setSearch] = useState("");
  const [dialog, setDialog] = useState(null);
  const [refusedName, setRefusedName] = useState(null);
  const [testMetadataOpen, setTestMetadataOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState(null);
  const stacked = useCardLayout();

  const { data: properties, isLoading, error, refetch } = useCustomProperties();
  const openForm = useRef(null);
  const submittedForm = useRef(null);
  useEffect(() => {
    openForm.current = dialog;
    return () => {
      openForm.current = null;
    };
  }, [dialog]);
  const formIsOpen = () =>
    openForm.current !== null && openForm.current === submittedForm.current;
  const createMutation = useCreateCustomProperty({ formIsOpen });
  const updateMutation = useUpdateCustomProperty({ formIsOpen });
  const deleteMutation = useDeleteCustomProperty();

  const all = useMemo(() => properties || [], [properties]);
  const rows = useMemo(
    () => all.filter((p) => matches(p, search.trim())),
    [all, search],
  );
  const snippet = useMemo(() => sendSnippet(all), [all]);
  const columns = useMemo(
    () =>
      all.some(hasStoredDefault)
        ? COLUMNS
        : COLUMNS.filter((column) => column.colId !== "stored_default"),
    [all],
  );

  const closeDialog = () => {
    setDialog(null);
    setRefusedName(null);
  };

  const save = (payload) => {
    setRefusedName(null);
    submittedForm.current = dialog;
    const editing = Boolean(payload.id);
    const mutation = editing ? updateMutation : createMutation;
    mutation.mutate(payload, {
      onSuccess: () => {
        enqueueSnackbar(editing ? "Property saved" : "Property added", {
          variant: "success",
        });
        closeDialog();
      },
      onError: (err) => {
        const nameProblem = err?.details?.name?.[0];
        if (nameProblem) {
          if (formIsOpen()) {
            setRefusedName({ name: payload.name, problem: nameProblem });
          }
          return;
        }
        enqueueSnackbar(
          err?.message ||
            err?.response?.data?.message ||
            (editing
              ? "Failed to save the property"
              : "Failed to add the property"),
          { variant: "error" },
        );
      },
    });
  };

  const remove = () => {
    if (!deleteTarget) return;
    deleteMutation.mutate(deleteTarget.id, {
      onSuccess: () => {
        enqueueSnackbar("Property deleted", { variant: "success" });
        setDeleteTarget(null);
      },
      onError: () =>
        enqueueSnackbar("Failed to delete the property", { variant: "error" }),
    });
  };

  let content;
  if (isLoading) {
    content = (
      <Stack spacing={1} data-testid="custom-properties-loading">
        <Skeleton variant="rounded" height={32} width={320} />
        {stacked ? (
          <StackedCardsSkeleton />
        ) : (
          <Skeleton variant="rounded" height={160} />
        )}
      </Stack>
    );
  } else if (error) {
    content = (
      <GatewayEmptyState
        variant="error"
        icon="properties"
        title="Couldn't load custom properties"
        description={loadErrorSentence(error)}
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  } else {
    const none = all.length === 0;
    content = (
      <>
        {!none && (
          <GatewayFilterBar
            search={search}
            onSearchChange={setSearch}
            searchPlaceholder="Search properties"
          />
        )}
        {all.some(hasRules) && (
          <Typography typography="s2" color="text.secondary">
            {RULES_CHECKED_BY_VALIDATE_API}
          </Typography>
        )}
        {stacked && rows.length > 0 ? (
          <CustomPropertyCards
            rows={rows}
            typeLabel={(type) => TYPE_LABEL[type] || type}
            reserved={reservedReason}
            showStoredDefault={all.some(hasStoredDefault)}
            renderActions={(property) => (
              <RowActions
                data={property}
                context={{
                  canEdit,
                  onEdit: (p) => setDialog({ property: p }),
                  onDelete: setDeleteTarget,
                }}
              />
            )}
          />
        ) : (
          <GatewayGrid
            rowData={rows}
            columnDefs={columns}
            stateKey="gateway-custom-properties"
            getRowId={(params) => params.data.id}
            rowHeight={ROW_HEIGHT}
            height={Math.max(rows.length, 1) * ROW_HEIGHT + 42}
            context={{
              canEdit,
              onEdit: (property) => setDialog({ property }),
              onDelete: setDeleteTarget,
            }}
            emptyState={
              none
                ? {
                    icon: "properties",
                    title: "No custom properties yet",
                    description:
                      "Declare the metadata your requests carry, such as tenant or feature, so it can be shown as a column in Logs.",
                    actionLabel: canEdit ? "Add property" : undefined,
                    onAction: canEdit
                      ? () => setDialog({ property: null })
                      : undefined,
                  }
                : { variant: "no-results", onAction: () => setSearch("") }
            }
          />
        )}
        {snippet.count > 0 && (
          <SettingsPanel
            title="Send them with a request"
            description="Add the properties to the x-agentcc-metadata header, or to the request body's metadata. The gateway records each one on the request."
          >
            <CodeLine label="Header" code={snippet.header} />
            <CodeLine label="Request body" code={snippet.body} />
            <Typography typography="s2" color="text.secondary">
              Show a property as a column in{" "}
              <Link
                color="text.link"
                component={RouterLink}
                href={paths.dashboard.gateway.logs}
                underline="hover"
              >
                Logs
              </Link>{" "}
              (Columns, Custom properties).
            </Typography>
          </SettingsPanel>
        )}
      </>
    );
  }

  return (
    <GatewayPageFrame
      adminNotice
      title="Custom properties"
      description="The metadata your requests carry, such as tenant or feature, declared so Logs can show it as a column."
      actions={
        <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
          <Button
            variant="outlined"
            onClick={() => setTestMetadataOpen(true)}
            disabled={isLoading || Boolean(error)}
          >
            Test metadata
          </Button>
          {/* While the list is empty the tile holds the one create action;
              while it failed to load there is nothing to add to yet. */}
          {!error && !(!isLoading && all.length === 0 && canEdit) && (
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                onClick={() => setDialog({ property: null })}
                disabled={!canEdit}
              >
                Add property
              </Button>
            </GatewayAdminOnly>
          )}
        </Stack>
      }
    >
      {content}

      {testMetadataOpen && (
        <TestMetadataDialog
          open
          onClose={() => setTestMetadataOpen(false)}
          properties={all}
        />
      )}

      <CreateEditPropertyDialog
        open={dialog !== null}
        onClose={closeDialog}
        onSubmit={save}
        refusedName={refusedName}
        property={dialog?.property || null}
        isPending={createMutation.isPending || updateMutation.isPending}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        onConfirm={remove}
        title={`Delete ${deleteTarget?.name ?? "property"}?`}
        message="Requests keep the values they were logged with; this cannot be undone."
        confirmLabel="Delete property"
        confirmColor="error"
        isLoading={deleteMutation.isPending}
        showClose
      />
    </GatewayPageFrame>
  );
}
