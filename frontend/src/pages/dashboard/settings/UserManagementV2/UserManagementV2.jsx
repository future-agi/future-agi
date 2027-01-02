import PropTypes from "prop-types";
import PageHeader from "src/components/page-header";
import { Box, Button } from "@mui/material";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Helmet } from "react-helmet-async";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { InviteLinkCell } from "./invite-links";
import UserHeaders from "./UserHeaders";
import GridTable from "./GridTable";
import { getUserQueryOptions } from "./getUserQueryOptions";
import { useQueryClient } from "@tanstack/react-query";
import { fDateLocal } from "src/utils/format-time";
import { LocalDateTime } from "src/components/date-time/LocalDateTime";
import {
  ProcessingStatusCell,
  ActionRender,
  OrgRoleCell,
  WorkspaceRoleCell,
  WorkspaceChipsCell,
  canManageUsersFor,
  useCanSendInvite,
} from "./CellRender";
import AllActionForm from "./AllActionForm";
import WorkspaceDetailPanel from "./WorkspaceDetailPanel";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useLocation, useNavigate, useParams } from "react-router";
import BackButton from "src/sections/develop-detail/Common/BackButton";
import { useUserManagementStore } from "./UserManagementStore";
import { endpoints } from "src/utils/axios";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import { safeGridSortModelToMemberListSort } from "./memberListGridQuery";
import { useFalconChange } from "src/sections/falcon-ai/helpers/falconChanges";

const UserManagementV2 = ({ workspaceScope = false }) => {
  const { workspaceId: workspaceIdParam } = useParams();
  let workspaceId = workspaceIdParam;

  const location = useLocation();
  const navigate = useNavigate();
  const { role, user, orgLevel, effectiveLevel } = useAuthContext();
  const { currentWorkspaceId } = useWorkspace();
  const queryClient = useQueryClient();
  const gridApiRef = useRef(null);
  const loadGenerationRef = useRef(0);
  const [loadError, setLoadError] = useState(null);
  const [inviteUser, setInviteUser] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedStatus, setSelectedStatus] = useState("");
  const [selectedRole, setSelectedRole] = useState("");
  const { setUsersList } = useUserManagementStore();
  workspaceId = workspaceId ?? currentWorkspaceId ?? user?.default_workspace_id;
  // The form a row's menu opened, that row, and the workspace it opened in.
  // It lives here, not in the row's cell: a table reload builds the cells
  // again, which would close a form held there. It acts on the workspace it
  // opened in, and a workspace change closes it with nothing sent.
  const [rowAction, setRowAction] = useState(null);
  const openRowAction = useCallback(
    (form, userData) => setRowAction({ form, userData, workspaceId }),
    [workspaceId],
  );
  useEffect(() => {
    setRowAction((open) => {
      if (open && open.workspaceId !== workspaceId) return null;
      return open;
    });
  }, [workspaceId]);

  const canManageUsers = canManageUsersFor({ orgLevel, effectiveLevel, role });

  const { allowed: canSendInvite } = useCanSendInvite(orgLevel, effectiveLevel);

  const { isOSS, isSuccess: modeConfirmed } = useDeploymentMode();
  // Gated on canManageUsers: the link embeds the accept token, so it is a
  // shareable credential.
  const useInviteLinks = modeConfirmed && isOSS && canManageUsers;

  const columnDefs = useMemo(
    () => [
      {
        headerName: "User name",
        field: "name",
        flex: 1,
        minWidth: 180,
        // Show expand chevron for master/detail rows in org-level view
        ...(!workspaceScope ? { cellRenderer: "agGroupCellRenderer" } : {}),
      },
      {
        headerName: "Organization role",
        field: "org_role",
        colId: "org_level",
        flex: 1,
        minWidth: 140,
        cellRenderer: OrgRoleCell,
        // The workspace member endpoint cannot sort by organisation role.
        ...(workspaceScope ? { sortable: false } : {}),
      },
      // Org-level view: show workspace chips; workspace-scoped view: show single role
      ...(workspaceScope
        ? [
            {
              headerName: "Workspace role",
              field: "ws_role",
              colId: "ws_level",
              flex: 1,
              minWidth: 140,
              cellRenderer: WorkspaceRoleCell,
            },
          ]
        : [
            {
              headerName: "Workspaces",
              field: "workspaces",
              flex: 1.5,
              minWidth: 180,
              cellRenderer: WorkspaceChipsCell,
              sortable: false,
            },
          ]),
      {
        headerName: "Email",
        field: "email",
        flex: 1,
        minWidth: 200,
      },
      {
        headerName: "Status",
        field: "status",
        flex: 1,
        minWidth: 110,
        cellRenderer: ProcessingStatusCell,
      },
      {
        headerName: "Start date",
        field: "created_at",
        flex: 1,
        minWidth: 140,
        valueFormatter: (params) => fDateLocal(params.value),
        cellRenderer: (params) => (
          <LocalDateTime
            value={params.value}
            emptyText="No start date recorded"
          />
        ),
      },
      ...(useInviteLinks
        ? [
            {
              headerName: "Invite link",
              field: "invite_link",
              flex: 1.8,
              minWidth: 180,
              sortable: false,
              cellRenderer: InviteLinkCell,
            },
          ]
        : []),
      ...(canManageUsers
        ? [
            {
              headerName: " ",
              field: "action",
              width: 56,
              minWidth: 56,
              cellRenderer: ActionRender,
              cellRendererParams: {
                workspaceScope,
                workspaceId,
                onOpenActionForm: openRowAction,
              },
              sortable: false,
            },
          ]
        : []),
    ],
    [
      canManageUsers,
      workspaceScope,
      workspaceId,
      useInviteLinks,
      openRowAction,
    ],
  );

  // When workspaceScope is true, use workspace-specific member endpoint
  const wsEndpoint =
    workspaceScope && workspaceId
      ? endpoints.rbac.workspaceMemberList(workspaceId)
      : undefined;

  const getDataSource = (
    queryClient,
    searchQuery,
    selectedStatus,
    selectedRole,
    workspaceId,
  ) => {
    const generation = ++loadGenerationRef.current;
    return {
      getRows: async (params) => {
        const { request } = params;
        const pageNumber = Math.floor(request.startRow / 20);
        const sort = safeGridSortModelToMemberListSort(request?.sortModel, {
          workspaceScope,
        });
        const search = searchQuery || "";

        try {
          const queryOptions = getUserQueryOptions(
            {
              pageNumber,
              sort,
              search: search,
              filterStatus: selectedStatus ? [selectedStatus] : [],
              filterRole: selectedRole ? [selectedRole] : [],
              workspaceId,
              endpoint: wsEndpoint,
            },
            { staleTime: 5000 },
          );
          const data = await queryClient.fetchQuery({ ...queryOptions });
          const stale = generation !== loadGenerationRef.current;
          const responseData = data?.data?.result || data?.data;
          const rows = responseData?.results || [];
          const totalRows = responseData?.total || rows.length;
          if (!stale) {
            setLoadError(null);
            setUsersList(rows);
            params.api.setGridOption("context", {
              totalRowCount: totalRows,
            });
          }

          params.success({
            rowData: rows,
            rowCount: totalRows,
          });
        } catch (e) {
          params.fail();
          if (
            generation === loadGenerationRef.current &&
            (request?.startRow ?? 0) === 0
          ) {
            setLoadError(e);
          }
        }
      },
    };
  };

  const handleRetry = useCallback(() => {
    loadGenerationRef.current += 1;
    setLoadError(null);
  }, []);

  useEffect(() => {
    loadGenerationRef.current += 1;
    setLoadError(null);
    if (gridApiRef?.current?.api) {
      gridApiRef?.current?.api?.collapseAll();

      const dataSource = getDataSource(
        queryClient,
        searchQuery,
        selectedStatus,
        selectedRole,
        workspaceId,
      );
      gridApiRef.current?.api?.setGridOption(
        "serverSideDatasource",
        dataSource,
      );
      // Optionally refresh the data
      gridApiRef?.current?.api?.refreshServerSide({ purge: true });
    }
  }, [searchQuery, selectedStatus, selectedRole, workspaceId, queryClient]);

  useFalconChange(() => {
    queryClient.invalidateQueries({ queryKey: ["user-detail"] });
    gridApiRef.current?.api?.refreshServerSide({ purge: false });
  });

  const onGridReady = useCallback(
    (params) => {
      const dataSource = getDataSource(
        queryClient,
        searchQuery,
        selectedStatus,
        selectedRole,
        workspaceId,
      );
      params.api.setGridOption("serverSideDatasource", dataSource);
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [queryClient, searchQuery, selectedStatus, selectedRole, workspaceId],
  );
  const pageTitle = useMemo(() => {
    // Only show workspace name when navigated via /workspace/:workspaceId
    if (workspaceIdParam && location?.state?.workspaceName) {
      return location.state.workspaceName;
    }
    return "Members";
  }, [workspaceIdParam, location]);

  return (
    <>
      <Helmet>
        <title>
          {workspaceScope ? "Workspace Members" : "User Management"}
        </title>
      </Helmet>
      <Box sx={{ paddingX: "2px" }}>
        {workspaceId && !workspaceScope && (
          <Box mb={2} display="flex" gap={2}>
            <BackButton onBack={() => navigate(-1)} />
          </Box>
        )}
        <PageHeader
          title={pageTitle}
          description={
            workspaceScope
              ? "Manage workspace members and their roles"
              : "Manage who has access to workspace"
          }
          sx={{ mb: 0 }}
        />
        <Box
          sx={{
            paddingX: 0,
            paddingY: 2,
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: 2,
            width: "100%",
            justifyContent: "space-between",
          }}
        >
          <UserHeaders
            searchQuery={searchQuery}
            setSearchQuery={setSearchQuery}
            selectedStatus={selectedStatus}
            setSelectedStatus={setSelectedStatus}
            selectedRole={selectedRole}
            setSelectedRole={setSelectedRole}
          />
          {(canSendInvite || canManageUsers) && (
            <Button
              variant="contained"
              color="primary"
              onClick={() => setInviteUser(true)}
            >
              Invite User
            </Button>
          )}
        </Box>
        <AllActionForm
          openActionForm={inviteUser ? { action: "invite-user" } : null}
          onClose={() => setInviteUser(false)}
          gridApi={gridApiRef?.current?.api}
          workspaceId={workspaceId}
        />
        {rowAction && (
          <AllActionForm
            key={`${rowAction.userData?.id}:${rowAction.form.action}`}
            openActionForm={rowAction.form}
            onClose={() => setRowAction(null)}
            userData={rowAction.userData}
            gridApi={gridApiRef?.current?.api}
            workspaceId={rowAction.workspaceId}
          />
        )}
        {/* table data */}
        <Box
          sx={{
            height: `calc(100vh - ${workspaceId && !workspaceScope ? 210 : 160}px)`,
          }}
        >
          {loadError ? (
            <ListLoadError
              thing="members"
              error={loadError}
              onRetry={handleRetry}
            />
          ) : (
            <GridTable
              // @ts-ignore
              onGridReady={onGridReady}
              ref={gridApiRef}
              columnDefs={columnDefs}
              otherGridOption={
                workspaceScope
                  ? {}
                  : {
                      masterDetail: true,
                      detailCellRenderer: WorkspaceDetailPanel,
                      detailRowAutoHeight: true,
                      keepDetailRows: true,
                      isRowMaster: (data) =>
                        data?.workspaces?.length > 0 &&
                        data?.status === "Active",
                    }
              }
            />
          )}
        </Box>
      </Box>
    </>
  );
};

UserManagementV2.propTypes = {
  workspaceScope: PropTypes.bool,
};

export default UserManagementV2;
