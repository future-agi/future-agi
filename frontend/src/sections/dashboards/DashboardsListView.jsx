import { ClosableDialog } from "src/components/custom-dialog";
import EmptyState from "src/components/empty-state";
import React, { useState, useMemo } from "react";
import PageHeader from "src/components/page-header";
import PropTypes from "prop-types";
import {
  Avatar,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { LoadingScreen } from "src/components/loading-screen";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import {
  useDashboardList,
  useCreateDashboard,
  useDeleteDashboard,
  useExportDashboard,
  useImportDashboard,
} from "src/hooks/useDashboards";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import SvgColor from "src/components/svg-color";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useSnackbar } from "src/components/snackbar";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { format } from "date-fns";
import useCanEditDashboard from "./hooks/useCanEditDashboard";
import ImportDashboardDialog from "./ImportDashboardDialog";
import { downloadDashboardJson } from "./dashboardExportImport";

const DASHBOARD_DOCS_URL =
  "https://docs.futureagi.com/docs/observe/features/dashboard";

function getInitials(name) {
  if (!name) return "?";
  const parts = name.trim().split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return name.slice(0, 2).toUpperCase();
}

function formatDashboardDate(date) {
  if (!date) return "";
  try {
    return format(new Date(date), "dd-MM-yyyy");
  } catch {
    return "";
  }
}

function CreatorAvatar({ db }) {
  const creatorName = db.created_by?.name || db.created_by?.email || "";
  if (!creatorName) return null;

  return (
    <Tooltip
      classes={{ tooltip: "ds-hovercard" }}
      placement="bottom-start"
      arrow
      componentsProps={{
        tooltip: {
          sx: {
            minWidth: 240,
          },
        },
        arrow: {
          sx: {
            "&::before": {},
          },
        },
      }}
      title={
        <Box>
          <Stack direction="row" alignItems="center" gap={1.5}>
            <Avatar
              sx={{
                width: 24,
                height: 24,
                fontSize: "11px",
                fontWeight: 600,
              }}
            >
              {getInitials(creatorName)}
            </Avatar>
            <Box>
              <Typography
                variant="body2"
                sx={{
                  fontWeight: 500,
                  color: "text.primary",
                  lineHeight: 1.3,
                }}
              >
                Created by {creatorName}
              </Typography>
              <Typography
                variant="caption"
                sx={{
                  color: "text.secondary",
                }}
              >
                {db.created_at
                  ? format(
                      new Date(db.created_at),
                      "MMM d, yyyy \u00b7 h:mm a",
                    )
                  : ""}
              </Typography>
            </Box>
          </Stack>

          {db.updated_by && (
            <Box
              sx={{
                borderTop: "1px solid",
                borderColor: "divider",
                mt: 1.5,
                pt: 1.5,
              }}
            >
              <Typography
                variant="caption"
                sx={{
                  color: "text.secondary",
                  display: "block",
                }}
              >
                Last edited by {db.updated_by.name || db.updated_by.email}
              </Typography>
              <Typography
                variant="caption"
                sx={{
                  color: "text.secondary",
                }}
              >
                {db.updated_at
                  ? format(new Date(db.updated_at), "MMM d, yyyy \u00b7 h:mm a")
                  : ""}
              </Typography>
            </Box>
          )}
        </Box>
      }
    >
      <Box
        onClick={(e) => e.stopPropagation()}
        sx={{ display: "inline-flex", flexShrink: 0, cursor: "default" }}
      >
        <Avatar
          sx={{
            width: 26,
            height: 26,
            fontSize: "11px",
            fontWeight: 600,
          }}
        >
          {getInitials(creatorName)}
        </Avatar>
      </Box>
    </Tooltip>
  );
}

CreatorAvatar.propTypes = {
  db: PropTypes.shape({
    created_by: PropTypes.shape({
      name: PropTypes.string,
      email: PropTypes.string,
    }),
    created_at: PropTypes.string,
    updated_by: PropTypes.shape({
      name: PropTypes.string,
      email: PropTypes.string,
    }),
    updated_at: PropTypes.string,
  }).isRequired,
};

export default function DashboardsListView() {
  const theme = useTheme();
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();

  const { canCreate, canDelete } = useCanEditDashboard();

  const {
    data: dashboards = [],
    isLoading,
    isError,
    isFetching,
    refetch,
  } = useDashboardList();
  const createMutation = useCreateDashboard();
  const deleteMutation = useDeleteDashboard();
  const exportMutation = useExportDashboard();
  const importMutation = useImportDashboard();

  const [createOpen, setCreateOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [exportingId, setExportingId] = useState(null);
  const [newName, setNewName] = useState("");
  const [newDescription, setNewDescription] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [creatorFilter, setCreatorFilter] = useState([]);
  const [creatorMenuAnchor, setCreatorMenuAnchor] = useState(null);

  const creators = useMemo(() => {
    const map = new Map();
    dashboards.forEach((d) => {
      const u = d?.created_by;
      if (u?.email && !map.has(u.email)) {
        map.set(u.email, u.name || u.email);
      }
    });
    return Array.from(map, ([email, name]) => ({ email, name }));
  }, [dashboards]);

  const filteredDashboards = useMemo(() => {
    let list = dashboards;
    if (searchQuery.trim()) {
      const q = searchQuery.toLowerCase();
      list = list.filter((d) => d?.name?.toLowerCase().includes(q));
    }
    if (creatorFilter.length > 0) {
      list = list.filter((d) => creatorFilter.includes(d?.created_by?.email));
    }
    return list;
  }, [dashboards, searchQuery, creatorFilter]);

  const handleCreate = async () => {
    const name = newName.trim() || "Untitled";

    try {
      const res = await createMutation.mutateAsync({
        name,
        description: newDescription.trim(),
      });
      const id = res.data?.result?.id;
      if (id) navigate(paths.dashboard.dashboards.detail(id));
      setNewName("");
      setNewDescription("");
    } catch {
      enqueueSnackbar("Failed to create dashboard", { variant: "error" });
    }
  };

  const [deleteTarget, setDeleteTarget] = useState(null);

  const handleDelete = (e, db) => {
    e.stopPropagation();
    setDeleteTarget(db);
  };

  const confirmDelete = () => {
    if (!deleteTarget) return;
    deleteMutation.mutate(deleteTarget.id, {
      onSuccess: () =>
        enqueueSnackbar("Dashboard deleted", { variant: "success" }),
      onError: () => enqueueSnackbar("Failed to delete", { variant: "error" }),
    });
    setDeleteTarget(null);
  };

  const handleExport = async (e, db) => {
    e.stopPropagation();
    if (exportingId) return;
    setExportingId(db.id);
    try {
      const res = await exportMutation.mutateAsync(db.id);
      const payload = res?.data?.result;
      if (!payload) {
        throw new Error("Empty export payload");
      }
      downloadDashboardJson(payload, db.name);
      enqueueSnackbar("Dashboard exported as JSON", { variant: "success" });
    } catch {
      enqueueSnackbar("Failed to export dashboard", { variant: "error" });
    } finally {
      setExportingId(null);
    }
  };

  const handleImport = async (payload) => {
    const res = await importMutation.mutateAsync(payload);
    const id = res?.data?.result?.id;
    enqueueSnackbar("Dashboard imported", { variant: "success" });
    if (id) {
      navigate(paths.dashboard.dashboards.detail(id));
    }
  };

  if (isLoading) {
    return <LoadingScreen sx={{ height: "60vh" }} />;
  }

  return (
    <Box
      sx={{
        padding: theme.spacing(2),
        display: "flex",
        flex: 1,
        flexDirection: "column",
        gap: theme.spacing(2),
        bgcolor: "background.paper",
        height: "100%",
      }}
    >
      <PageHeader
        title="Dashboards"
        description="Build charts from traces, evals and cost to monitor your agents over time."
        sx={{ mb: 0 }}
      />

      {/* Search + Actions row */}
      {dashboards.length > 0 && (
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
        >
          <Stack direction="row" gap={1} alignItems="center">
            <FormSearchField
              size="small"
              placeholder="Search"
              searchQuery={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              sx={{
                minWidth: "250px",
                "& .MuiOutlinedInput-root": { height: "30px" },
              }}
            />
            <Button
              size="small"
              variant={creatorFilter.length > 0 ? "contained" : "outlined"}
              onClick={(e) => setCreatorMenuAnchor(e.currentTarget)}
              startIcon={<Iconify icon="solar:user-linear" width={18} />}
              endIcon={
                <Iconify icon="solar:alt-arrow-down-linear" width={14} />
              }
              sx={{
                borderColor: "divider",
                color: creatorFilter.length > 0 ? undefined : "text.secondary",
                whiteSpace: "nowrap",
              }}
            >
              {creatorFilter.length === 0
                ? "Created by anyone"
                : creatorFilter.length === 1
                  ? creators.find((c) => c.email === creatorFilter[0])?.name ||
                    creatorFilter[0]
                  : `${creatorFilter.length} creators`}
            </Button>
            <Menu
              anchorEl={creatorMenuAnchor}
              open={Boolean(creatorMenuAnchor)}
              onClose={() => setCreatorMenuAnchor(null)}
              slotProps={{
                paper: {
                  sx: { minWidth: 240, mt: 0.5 },
                },
              }}
            >
              <MenuItem onClick={() => setCreatorFilter([])} sx={{ py: 0.5 }}>
                <Checkbox
                  size="small"
                  checked={creatorFilter.length === 0}
                  sx={{ mr: 0.5 }}
                />
                <Stack direction="row" alignItems="center" gap={1}>
                  <Iconify icon="solar:users-group-rounded-linear" width={14} />
                  <Typography variant="body2">Anyone</Typography>
                </Stack>
              </MenuItem>
              <Divider />
              {creators.map((c) => {
                const checked = creatorFilter.includes(c.email);
                return (
                  <MenuItem
                    key={c.email}
                    onClick={() => {
                      setCreatorFilter((prev) =>
                        checked
                          ? prev.filter((e) => e !== c.email)
                          : [...prev, c.email],
                      );
                    }}
                    sx={{ py: 0.5 }}
                  >
                    <Checkbox size="small" checked={checked} sx={{ mr: 0.5 }} />
                    <Stack direction="row" alignItems="center" gap={1}>
                      <Avatar
                        sx={{
                          width: 22,
                          height: 22,
                          fontSize: "11px",
                          fontWeight: 600,
                        }}
                      >
                        {getInitials(c.name)}
                      </Avatar>
                      <Typography variant="body2">{c.name}</Typography>
                    </Stack>
                  </MenuItem>
                );
              })}
            </Menu>
          </Stack>
          <Stack direction="row" gap={1}>
            <Button
              variant="outlined"
              size="small"
              sx={{
                flexShrink: 0,
              }}
              onClick={() => {
                window.open(DASHBOARD_DOCS_URL, "_blank");
              }}
            >
              <SvgColor
                src="/assets/icons/agent/docs.svg"
                sx={{ height: 14, width: 14, mr: 1 }}
              />
              <Typography typography="s2" fontWeight="fontWeightMedium">
                View Docs
              </Typography>
            </Button>
            <CustomTooltip
              show={!canCreate}
              type=""
              title="You don't have permission to import dashboards."
              size="small"
              arrow
            >
              <span>
                <Button
                  variant="outlined"
                  size="small"
                  startIcon={<Iconify icon="solar:import-linear" width={16} />}
                  onClick={() => setImportOpen(true)}
                  disabled={!canCreate}
                >
                  Import JSON
                </Button>
              </span>
            </CustomTooltip>
            <CustomTooltip
              show={!canCreate}
              type=""
              title="You don't have permission to create dashboards."
              size="small"
              arrow
            >
              <span>
                <Button
                  variant="contained"
                  color="primary"
                  startIcon={
                    createMutation.isPending ? (
                      <CircularProgress size={16} color="inherit" />
                    ) : (
                      <Iconify icon="solar:add-linear" />
                    )
                  }
                  onClick={handleCreate}
                  disabled={createMutation.isPending || !canCreate}
                >
                  {createMutation.isPending
                    ? "Creating..."
                    : "Create Dashboard"}
                </Button>
              </span>
            </CustomTooltip>
          </Stack>
        </Stack>
      )}

      {/* Dashboard list */}
      <Box sx={{ flex: 1 }}>
        {isError && dashboards.length === 0 ? (
          <EmptyState
            icon="solar:danger-triangle-linear"
            title="Couldn't load dashboards"
            description="The list didn't load. Your dashboards weren't changed."
            action={
              <Button
                variant="outlined"
                size="small"
                onClick={() => refetch()}
                disabled={isFetching}
              >
                {isFetching ? "Retrying..." : "Retry"}
              </Button>
            }
          />
        ) : filteredDashboards.length === 0 ? (
          searchQuery || creatorFilter.length > 0 ? (
            <EmptyState
              variant="no-results"
              icon="solar:magnifier-linear"
              title="No dashboards match your filters"
              onClearFilters={() => {
                setSearchQuery("");
                setCreatorFilter([]);
              }}
            />
          ) : (
            <EmptyLayout
              title="No dashboards yet"
              description="Chart traces, evals and environment metrics side by side, with your own filters and time ranges."
              link={DASHBOARD_DOCS_URL}
              linkText="Read the docs"
              icon="/assets/icons/navbar/ic_dashboard.svg"
              action={
                <Stack direction="row" spacing={1} justifyContent="center">
                  <CustomTooltip
                    show={!canCreate}
                    type=""
                    title="You don't have permission to import dashboards."
                    size="small"
                    arrow
                  >
                    <span>
                      <Button
                        variant="outlined"
                        size="small"
                        startIcon={
                          <Iconify icon="solar:import-linear" width={16} />
                        }
                        onClick={() => setImportOpen(true)}
                        disabled={!canCreate}
                      >
                        Import JSON
                      </Button>
                    </span>
                  </CustomTooltip>
                  <CustomTooltip
                    show={!canCreate}
                    type=""
                    title="You don't have permission to create dashboards."
                    size="small"
                    arrow
                  >
                    <span>
                      <Button
                        variant="contained"
                        color="primary"
                        size="small"
                        onClick={handleCreate}
                        disabled={createMutation.isPending || !canCreate}
                      >
                        {createMutation.isPending
                          ? "Creating..."
                          : "Create dashboard"}
                      </Button>
                    </span>
                  </CustomTooltip>
                </Stack>
              }
            />
          )
        ) : (
          <Stack spacing={1}>
            {/* Column headers */}
            <Stack
              direction="row"
              alignItems="center"
              sx={{ px: 2, py: 0.75 }}
            >
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
                sx={{ flex: 1, mr: 2, minWidth: 0 }}
              >
                Name
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
                sx={{
                  width: 112,
                  mr: 2,
                  whiteSpace: "nowrap",
                  flexShrink: 0,
                  // A phone has no room for every fixed column and the name.
                  [theme.breakpoints.down("sm")]: { width: 88 },
                }}
              >
                Last Modified
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
                sx={{
                  width: 180,
                  mr: 1,
                  whiteSpace: "nowrap",
                  flexShrink: 0,
                  [theme.breakpoints.down("sm")]: { display: "none" },
                }}
              >
                Created By
              </Typography>
              <Box sx={{ width: canDelete ? 64 : 30, flexShrink: 0 }} />
            </Stack>

            {filteredDashboards.map((db) => {
              const creatorName =
                db.created_by?.name || db.created_by?.email || "";
              const widgetCount = db.widget_count || 0;
              return (
                <Stack
                  key={db.id}
                  direction="row"
                  alignItems="center"
                  role="button"
                  tabIndex={0}
                  aria-label={`Open dashboard ${db.name || "Untitled"}`}
                  onClick={() =>
                    navigate(paths.dashboard.dashboards.detail(db.id))
                  }
                  onKeyDown={(e) => {
                    // Keys pressed on the row's own Delete button stay with it.
                    if (e.target !== e.currentTarget) return;
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      navigate(paths.dashboard.dashboards.detail(db.id));
                    }
                  }}
                  sx={{
                    px: 2,
                    py: 1.25,
                    cursor: "pointer",
                    borderRadius: "8px",
                    border: 1,
                    borderColor: "divider",
                    transition: "all 0.15s",
                    "&:hover": {
                      bgcolor: "action.hover",
                      borderColor: "border.hover",
                      "& .row-actions": { opacity: 1 },
                    },
                    "&:focus-within .row-actions": { opacity: 1 },
                    "&:focus-visible": {
                      outline: `2px solid ${theme.palette.border.focus}`,
                      outlineOffset: 2,
                    },
                  }}
                >
                  <Iconify
                    icon="solar:widget-4-linear"
                    width={18}
                    sx={{ color: "primary.main", mr: 1.5, flexShrink: 0 }}
                  />

                  <Typography
                    variant="body2"
                    fontWeight={600}
                    noWrap
                    sx={{ flex: 1, mr: 2, minWidth: 0 }}
                  >
                    {db.name}
                  </Typography>

                  <Typography
                    variant="caption"
                    color="text.disabled"
                    sx={{ mr: 1.5, whiteSpace: "nowrap", flexShrink: 0 }}
                  >
                    {`${widgetCount} widget${widgetCount === 1 ? "" : "s"}`}
                  </Typography>

                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{
                      width: 112,
                      mr: 2,
                      whiteSpace: "nowrap",
                      flexShrink: 0,
                      [theme.breakpoints.down("sm")]: { width: 88 },
                    }}
                  >
                    {formatDashboardDate(db.updated_at || db.created_at)}
                  </Typography>

                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    sx={{
                      width: 180,
                      mr: 1,
                      flexShrink: 0,
                      minWidth: 0,
                      [theme.breakpoints.down("sm")]: { display: "none" },
                    }}
                  >
                    {creatorName ? (
                      <>
                        <CreatorAvatar db={db} />
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          noWrap
                          sx={{ minWidth: 0 }}
                        >
                          {creatorName}
                        </Typography>
                      </>
                    ) : (
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        noWrap
                        sx={{ minWidth: 0 }}
                      >
                        Unknown
                      </Typography>
                    )}
                  </Stack>

                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    className="row-actions"
                    sx={{
                      opacity: exportingId === db.id ? 1 : 0,
                      transition: "opacity 0.15s",
                      flexShrink: 0,
                    }}
                  >
                    <Tooltip title="Export dashboard as JSON">
                      <span>
                        <IconButton
                          size="small"
                          aria-label="Export dashboard as JSON"
                          onClick={(e) => handleExport(e, db)}
                          disabled={exportingId === db.id}
                        >
                          {exportingId === db.id ? (
                            <CircularProgress size={16} color="inherit" />
                          ) : (
                            <Iconify
                              icon="solar:download-minimalistic-linear"
                              width={18}
                            />
                          )}
                        </IconButton>
                      </span>
                    </Tooltip>
                    {canDelete && (
                      <IconButton
                        size="small"
                        aria-label="Delete dashboard"
                        onClick={(e) => handleDelete(e, db)}
                      >
                        <Iconify icon="solar:trash-bin-trash-linear" width={18} />
                      </IconButton>
                    )}
                  </Stack>
                </Stack>
              );
            })}
          </Stack>
        )}
      </Box>

      {/* Create dialog */}
      <ClosableDialog
        open={createOpen}
        onClose={() => {
          setCreateOpen(false);
          setNewName("");
          setNewDescription("");
        }}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
      >
        <DialogTitle sx={{ pb: 0 }}>
          <Typography variant="h6" fontWeight="fontWeightSemiBold">
            Create Custom Dashboard
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            {
              "Enter the details for your new dashboard. You'll be able to add widgets after creation."
            }
          </Typography>
        </DialogTitle>
        <DialogContent sx={{ pt: "16px !important" }}>
          <Stack spacing={2}>
            <Box>
              <Typography
                variant="body2"
                fontWeight="fontWeightSemiBold"
                sx={{ mb: 0.5 }}
              >
                Dashboard name
                <Typography component="span" color="error.main">
                  *
                </Typography>
              </Typography>
              <TextField
                placeholder="Latency across tracing"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                fullWidth
                size="small"
              />
            </Box>
            <Box>
              <Typography
                variant="body2"
                fontWeight="fontWeightSemiBold"
                sx={{ mb: 0.5 }}
              >
                Add description
                <Typography component="span" color="error.main">
                  *
                </Typography>
              </Typography>
              <TextField
                placeholder="Tracks latency, error rate, and token usage for the QA agent over time"
                value={newDescription}
                onChange={(e) => setNewDescription(e.target.value)}
                multiline
                rows={2}
                fullWidth
                size="small"
              />
            </Box>
          </Stack>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button
            onClick={() => setCreateOpen(false)}
            sx={{ color: "text.primary" }}
          >
            Cancel
          </Button>
          <Button
            variant="contained"
            onClick={handleCreate}
            disabled={!newName.trim() || createMutation.isPending || !canCreate}
          >
            {createMutation.isPending ? "Creating..." : "Create"}
          </Button>
        </DialogActions>
      </ClosableDialog>

      <ImportDashboardDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        onImport={handleImport}
        isImporting={importMutation.isPending}
      />

      <ConfirmDialog
        open={!!deleteTarget}
        onClose={() => setDeleteTarget(null)}
        title="Delete Dashboard"
        content={`Are you sure you want to delete "${deleteTarget?.name}"? This action cannot be undone.`}
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={confirmDelete}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}
