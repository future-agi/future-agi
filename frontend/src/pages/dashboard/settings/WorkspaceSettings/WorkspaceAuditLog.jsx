// Settings › Audit log: supports both workspace-scoped audit entries
// (GET /model-hub/audit/?scope=workspace:<id>) and organization-level
// governance/security audit entries (GET /accounts/organization/audit-logs/).
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import {
  Link as RouterLink,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Chip,
  Collapse,
  Divider,
  MenuItem,
  Select,
  Stack,
  Tab,
  Tabs,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  CONTACT_URL,
  REASONS as UPGRADE_REASONS,
} from "src/components/oss-upgrade-gate/constants";
import { useAuthContext } from "src/auth/hooks";
import { AuditLogPanel } from "src/sections/common/Audit/AuditDrawer";
import { workspaceAuditScope } from "src/sections/common/Audit/auditModel";
import { useWorkspaceFromList } from "src/api/workspaces/list";
import { isAuditLogConfigured } from "src/api/develop/dataset-access";
import {
  formatOrgAuditAction,
  formatOrgAuditDetails,
  formatOrgAuditScope,
  matchesOrgAuditCategory,
  ORG_AUDIT_CATEGORIES,
  useOrganizationAuditLogPages,
} from "src/api/accounts/organizationAuditLogs";
import { paths } from "src/routes/paths";
import { fToNow } from "src/utils/format-time";

const isOrgAdminRole = (orgRole) => orgRole === "Owner" || orgRole === "Admin";

/**
 * Workspace admins (org Owner / Admin, or workspace level 8+) can see the
 * workspace audit log; org-level audit logs are restricted to org Owner / Admin.
 */
const canSeeWorkspaceAudit = (orgRole, wsLevel) =>
  isOrgAdminRole(orgRole) || Number(wsLevel ?? 0) >= 8;

function OrgAuditEntryRow({ entry }) {
  const [expanded, setExpanded] = useState(false);
  const details = useMemo(() => formatOrgAuditDetails(entry), [entry]);
  const scopeLabel = formatOrgAuditScope(entry.scope);

  return (
    <Box
      sx={{ borderBottom: 1, borderColor: "divider" }}
      data-testid="org-audit-entry"
    >
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        onClick={() => details.length > 0 && setExpanded((prev) => !prev)}
        onKeyDown={(e) => {
          if ((e.key === "Enter" || e.key === " ") && details.length > 0) {
            e.preventDefault();
            setExpanded((prev) => !prev);
          }
        }}
        sx={{
          py: 1.25,
          px: 0.75,
          borderRadius: 0.75,
          cursor: details.length > 0 ? "pointer" : "default",
          display: "flex",
          alignItems: "center",
          gap: 1,
          flexWrap: "wrap",
          "&:hover":
            details.length > 0 ? { bgcolor: "action.hover" } : undefined,
        }}
      >
        <Iconify
          icon={
            expanded
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={13}
          sx={{ opacity: details.length > 0 ? 0.7 : 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 220 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            flexWrap="wrap"
            useFlexGap
          >
            <Typography variant="s2" fontWeight={600} color="text.primary">
              {entry.actor_email || "System"}
            </Typography>
            <Typography variant="s2" color="text.primary">
              {formatOrgAuditAction(entry.action)}
            </Typography>
            {scopeLabel ? (
              <Chip size="small" variant="outlined" label={scopeLabel} />
            ) : null}
          </Stack>
        </Box>
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ whiteSpace: "nowrap" }}
        >
          {entry.created_at ? fToNow(entry.created_at) : "—"}
        </Typography>
      </Box>
      <Collapse in={expanded && details.length > 0} unmountOnExit>
        <Box
          sx={{ pl: 3.5, pb: 1.25, pr: 1 }}
          data-testid="org-audit-entry-details"
        >
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(120px, 160px) 1fr",
              columnGap: 2,
              rowGap: 0.5,
            }}
          >
            {details.map((item) => (
              <React.Fragment key={item.key}>
                <Typography
                  variant="s3"
                  fontWeight={600}
                  color="text.secondary"
                >
                  {item.label}
                </Typography>
                <Typography
                  variant="s3"
                  color="text.primary"
                  sx={{ wordBreak: "break-word" }}
                >
                  {item.value}
                </Typography>
              </React.Fragment>
            ))}
          </Box>
        </Box>
      </Collapse>
    </Box>
  );
}

OrgAuditEntryRow.propTypes = {
  entry: PropTypes.object.isRequired,
};

export function OrganizationAuditLogPanel({
  initialCategory = "all",
  initialAction = "",
  initialScope = "",
}) {
  const [category, setCategory] = useState(
    ORG_AUDIT_CATEGORIES.some((c) => c.key === initialCategory)
      ? initialCategory
      : "all",
  );
  const [actionFilter] = useState(initialAction);
  const [scopeFilter] = useState(initialScope);

  const queryParams = useMemo(
    () => ({
      ...(actionFilter ? { action: actionFilter } : {}),
      ...(scopeFilter ? { scope: scopeFilter } : {}),
    }),
    [actionFilter, scopeFilter],
  );

  const {
    data,
    isLoading,
    isError,
    error,
    refetch,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
  } = useOrganizationAuditLogPages(queryParams);

  const loadedResults = useMemo(() => {
    const seen = new Set();
    const entries = [];
    (data?.pages || []).forEach((page) => {
      (page.results || []).forEach((entry) => {
        if (!entry?.id || !seen.has(entry.id)) {
          if (entry?.id) seen.add(entry.id);
          entries.push(entry);
        }
      });
    });
    return entries;
  }, [data?.pages]);
  const total = data?.pages?.[data.pages.length - 1]?.total ?? 0;

  const filteredResults = useMemo(
    () =>
      loadedResults.filter((entry) => matchesOrgAuditCategory(entry, category)),
    [loadedResults, category],
  );

  // A failed entitlement lookup can also return 402. Keep Retry for those.
  const denial = isError && error?.statusCode === 402 ? error.code : null;
  const reason = UPGRADE_REASONS[denial];
  if (denial === "EE_CODE_UNAVAILABLE" || reason?.toLicense) {
    const link = reason.toLicense
      ? { component: RouterLink, to: paths.dashboard.settings.eeLicenses }
      : { href: CONTACT_URL, target: "_blank", rel: "noopener noreferrer" };
    return (
      <Box data-testid="organization-audit-log-panel">
        <Alert
          severity="info"
          data-testid="org-audit-license-required"
          action={
            <Button size="small" color="inherit" {...link}>
              {reason.label}
            </Button>
          }
        >
          <AlertTitle>A license is required to view the audit log</AlertTitle>
          Your organization still records audit events. {reason.needs}
        </Alert>
      </Box>
    );
  }

  const loadMore = hasNextPage ? (
    <Box
      sx={{
        mt: 2,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        gap: 1,
      }}
    >
      {isFetchNextPageError && !isFetchingNextPage && (
        <Alert severity="error" data-testid="org-audit-load-more-error">
          Could not load more events.
        </Alert>
      )}
      <Button
        variant="outlined"
        size="small"
        disabled={isFetchingNextPage}
        onClick={() => fetchNextPage()}
        data-testid="org-audit-load-more"
      >
        {isFetchingNextPage
          ? "Loading…"
          : isFetchNextPageError
            ? "Try again"
            : "Load more"}
      </Button>
    </Box>
  ) : null;

  return (
    <Box data-testid="organization-audit-log-panel">
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1.5}
        sx={{ mb: 2 }}
      >
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            Organization audit log
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Security, 2FA, membership, workspace, and gateway API key activity
            across your organization.
          </Typography>
        </Box>

        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography variant="caption" color="text.secondary">
            Category
          </Typography>
          <Select
            size="small"
            value={category}
            onChange={(e) => setCategory(e.target.value)}
            inputProps={{ "aria-label": "Audit category" }}
            data-testid="org-audit-category-select"
            sx={{ minWidth: 170 }}
          >
            {ORG_AUDIT_CATEGORIES.map((opt) => (
              <MenuItem key={opt.key} value={opt.key}>
                {opt.label}
              </MenuItem>
            ))}
          </Select>
        </Stack>
      </Stack>

      <Divider sx={{ mb: 1 }} />

      {isLoading ? (
        <Typography variant="body2" color="text.secondary" sx={{ py: 3 }}>
          Loading organization audit log…
        </Typography>
      ) : denial === "PLAN_FEATURE_MISSING" ? (
        <Alert
          severity="info"
          sx={{ my: 2 }}
          data-testid="org-audit-plan-required"
          action={
            <Button
              size="small"
              color="inherit"
              component={RouterLink}
              to={paths.dashboard.settings.pricing}
            >
              Plans &amp; Pricing
            </Button>
          }
        >
          Audit logs are part of the Security Pack or Enterprise.
        </Alert>
      ) : isError && !isFetchNextPageError ? (
        <Alert
          severity="error"
          sx={{ my: 2 }}
          action={
            <Button size="small" color="inherit" onClick={() => refetch()}>
              Retry
            </Button>
          }
        >
          Could not load organization audit logs.
        </Alert>
      ) : filteredResults.length === 0 ? (
        <>
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ py: 3 }}
            data-testid="org-audit-empty"
          >
            {hasNextPage
              ? `No matching events in the ${loadedResults.length} most recent of ${total}. Load more to search older events.`
              : "No organization audit events match the current filter."}
          </Typography>
          {loadMore}
        </>
      ) : (
        <>
          <Box data-testid="org-audit-list">
            {filteredResults.map((entry) => (
              <OrgAuditEntryRow key={entry.id} entry={entry} />
            ))}
          </Box>
          {loadMore}
        </>
      )}
    </Box>
  );
}

OrganizationAuditLogPanel.propTypes = {
  initialCategory: PropTypes.string,
  initialAction: PropTypes.string,
  initialScope: PropTypes.string,
};

export default function WorkspaceAuditLog() {
  const { workspaceId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const { workspace } = useWorkspaceFromList(workspaceId) ?? {};
  const { user } = useAuthContext();

  const orgAdmin = isOrgAdminRole(user?.organization_role);
  const canViewWorkspace = canSeeWorkspaceAudit(
    user?.organization_role,
    workspace?.user_ws_level,
  );
  const isOrgOnlyRoute = !workspaceId;
  const workspaceAuditAvailable = isAuditLogConfigured();

  const requestedTab = searchParams.get("tab");
  const initialCategory = searchParams.get("category") || "all";
  const initialAction = searchParams.get("action") || "";
  const initialScope = searchParams.get("scope") || "";

  const defaultTab =
    isOrgOnlyRoute ||
    (orgAdmin &&
      (requestedTab === "organization" ||
        initialCategory !== "all" ||
        Boolean(initialAction)))
      ? "organization"
      : "workspace";

  const [activeTab, setActiveTab] = useState(defaultTab);

  if (isOrgOnlyRoute && !orgAdmin) {
    return (
      <>
        <Helmet>
          <title>Audit log</title>
        </Helmet>
        <Box sx={{ maxWidth: 640 }} data-testid="workspace-audit-denied">
          <Typography variant="subtitle1">Audit log</Typography>
          <Typography color="text.secondary" sx={{ mt: 0.5 }}>
            Only organization owners and admins can view organization audit
            logs.
          </Typography>
        </Box>
      </>
    );
  }

  if (!isOrgOnlyRoute && !canViewWorkspace) {
    return (
      <>
        <Helmet>
          <title>Audit log</title>
        </Helmet>
        <Box sx={{ maxWidth: 640 }} data-testid="workspace-audit-denied">
          <Typography variant="subtitle1">Audit log</Typography>
          <Typography color="text.secondary" sx={{ mt: 0.5 }}>
            Only workspace admins can see this workspace&apos;s audit log.
          </Typography>
        </Box>
      </>
    );
  }

  if (!isOrgOnlyRoute && !workspaceAuditAvailable && !orgAdmin) {
    return (
      <>
        <Helmet>
          <title>Audit log</title>
        </Helmet>
        <Box sx={{ maxWidth: 640 }} data-testid="workspace-audit-unavailable">
          <Typography variant="subtitle1">Audit log</Typography>
          <Typography color="text.secondary" sx={{ mt: 0.5 }}>
            Workspace audit history is not available on this deployment.
          </Typography>
        </Box>
      </>
    );
  }

  const showWorkspaceTabs =
    !isOrgOnlyRoute && orgAdmin && workspaceAuditAvailable;
  const showOrganizationPanel =
    isOrgOnlyRoute ||
    (orgAdmin && (activeTab === "organization" || !workspaceAuditAvailable));

  const handleTabChange = (_event, nextTab) => {
    setActiveTab(nextTab);
    const nextParams = new URLSearchParams(searchParams);
    if (nextTab === "organization") {
      nextParams.set("tab", "organization");
    } else {
      nextParams.delete("tab");
    }
    setSearchParams(nextParams, { replace: true });
  };

  return (
    <>
      <Helmet>
        <title>Audit log</title>
      </Helmet>
      <Box
        sx={{ height: "100%", minHeight: 480, maxWidth: 960 }}
        data-testid="workspace-audit-log"
      >
        {showWorkspaceTabs ? (
          <Tabs
            value={activeTab}
            onChange={handleTabChange}
            aria-label="Audit log scope"
            sx={{ mb: 2, borderBottom: 1, borderColor: "divider" }}
          >
            <Tab
              value="workspace"
              label="Workspace"
              data-testid="audit-tab-workspace"
            />
            <Tab
              value="organization"
              label="Organization"
              data-testid="audit-tab-organization"
            />
          </Tabs>
        ) : null}

        {showOrganizationPanel ? (
          <OrganizationAuditLogPanel
            initialCategory={initialCategory}
            initialAction={initialAction}
            initialScope={initialScope}
          />
        ) : (
          <AuditLogPanel
            scope={workspaceAuditScope(workspaceId)}
            title={workspace?.display_name || workspace?.name || undefined}
          />
        )}
      </Box>
    </>
  );
}
