import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  alpha,
  Box,
  Button,
  Typography,
  useTheme,
  Autocomplete,
  TextField,
  Chip,
} from "@mui/material";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import ActionForm from "./ActionForm";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useWorkspacesList } from "src/api/workspaces/list";
import { Controller, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { LoadingButton } from "@mui/lab";
import axios, { endpoints } from "src/utils/axios";
import {
  orgRoleOptions,
  wsRoleOptions,
  LEVELS,
  orgLevelToString,
  wsLevelToString,
} from "./constant";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { InviteLinksResult, normalizeInvites } from "./invite-links";
import { ShowComponent } from "src/components/show";
import { useAuthContext } from "src/auth/hooks";
import ChipsInput from "src/components/ChipsInput/ChipsInput";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useUserManagementStore } from "./UserManagementStore";
import {
  MEMBER_GATEWAY_KEYS_WARNING,
  notifyMemberRemoved,
} from "src/utils/memberGatewayKeys";

const isValidEmail = (email) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim());
const formatItem = (email) => email.trim().toLowerCase();
const emailRules = {
  required: "At least one email is required",
  validate: (value) => value.length > 0 || "Please add at least one email",
};

const isExistingOrgMember = (member) => {
  if (!member?.email) return false;
  if (member.type === "invite") return false;
  if (
    member.status === "Pending" ||
    member.status === "Expired" ||
    member.status === "Deactivated"
  ) {
    return false;
  }
  return (
    member.type === "member" ||
    member.status === "Active" ||
    member.org_level != null ||
    Boolean(member.org_role)
  );
};

const getExistingMemberRoleLabel = (member) =>
  member?.org_role || orgLevelToString[member?.org_level] || "Member";

const alreadyThere = (count) =>
  `${count} ${count === 1 ? "person is" : "people are"} already in`;

// The invite keeps an existing member's organization role, and the role they
// have in each of their workspaces. So nothing changed for them without a
// workspace in it (Admin and Owner invites) or when they were in all of them.
// Which of the two it was is not known for a member who is not on the loaded
// page of the list.
const existingMembersNotices = (
  emails,
  workspaceAccess,
  membersByEmail,
  listedWorkspaceId,
) => {
  if (!workspaceAccess?.length) {
    return [
      [
        `${alreadyThere(emails.length)} this organization. Their role has not changed.`,
        { variant: "info" },
      ],
    ];
  }
  const loaded = emails
    .map((email) => membersByEmail.get(formatItem(email)))
    .filter(Boolean);
  const unchanged = loaded.filter((member) =>
    workspaceAccess.every(
      (ws) =>
        heldWorkspaceLevel(member, ws.workspace_id, listedWorkspaceId) != null,
    ),
  ).length;
  const added = loaded.length - unchanged;
  const unknown = emails.length - loaded.length;
  const notices = [];
  if (added > 0) {
    notices.push([
      `Added ${added} existing ${added === 1 ? "member" : "members"} to selected workspace(s)`,
      { variant: "success" },
    ]);
  }
  if (unchanged > 0) {
    notices.push([
      `${alreadyThere(unchanged)} the selected workspace(s). Their workspace role has not changed.`,
      { variant: "info" },
    ]);
  }
  if (unknown > 0) {
    notices.push([
      `${unknown} existing ${unknown === 1 ? "member has" : "members have"} access to the selected workspace(s). A role they already had there has not changed.`,
      { variant: "success" },
    ]);
  }
  return notices;
};

const areAllExistingOrgMembers = (emails, existingOrgMemberEmails) =>
  Array.isArray(emails) &&
  emails.length > 0 &&
  emails.every((email) =>
    existingOrgMemberEmails.has(email.trim().toLowerCase()),
  );

/**
 * Build Zod schema for invite form.
 */
const inviteFormSchema = (pendingInviteEmails, existingOrgMemberEmails) =>
  zodResolver(
    z
      .object({
        emails: z
          .array(z.string().email("Invalid email address"))
          .nonempty("At least one email is required")
          .refine(
            (emails) => {
              const duplicates = emails.filter((email) =>
                pendingInviteEmails.has(email.trim().toLowerCase()),
              );
              return duplicates.length === 0;
            },
            (emails) => {
              const duplicates = emails.filter((email) =>
                pendingInviteEmails.has(email.trim().toLowerCase()),
              );
              return {
                message:
                  duplicates?.length === 1
                    ? `The user ${duplicates[0]} has already been invited`
                    : `These users ${duplicates.join(", ")} have already been invited`,
              };
            },
          ),
        orgLevel: z.union([z.number(), z.literal("")]).optional().nullable(),
        wsLevel: z.number().optional().nullable(),
        workspaceIds: z.array(z.string()).optional(),
      })
      .refine(
        (data) => {
          if (areAllExistingOrgMembers(data.emails, existingOrgMemberEmails)) {
            return true;
          }
          return typeof data.orgLevel === "number";
        },
        {
          message: "Organization role is required",
          path: ["orgLevel"],
        },
      )
      .refine(
        (data) => {
          if (areAllExistingOrgMembers(data.emails, existingOrgMemberEmails)) {
            return Boolean(data.workspaceIds && data.workspaceIds.length > 0);
          }
          // Admin/Owner auto-access all workspaces, no selection needed
          if (
            typeof data.orgLevel === "number" &&
            data.orgLevel >= LEVELS.ADMIN
          ) {
            return true;
          }
          // Member/Viewer must have at least one workspace
          return Boolean(data.workspaceIds && data.workspaceIds.length > 0);
        },
        {
          message: "Please select at least one workspace",
          path: ["workspaceIds"],
        },
      ),
  );

/**
 * Build Zod schema for edit role form.
 */
const editRoleSchema = zodResolver(
  z.object({
    orgLevel: z.number().optional().nullable(),
    wsLevel: z.number().optional().nullable(),
    workspaceIds: z.array(z.string()).optional(),
    wsLevel_edit: z.number().optional().nullable(),
  }),
);

// The workspace role a Member, Operator or Viewer is given by default: no
// higher than their organization role (Viewer -> Workspace Viewer,
// Operator -> Workspace Operator, Member -> Workspace Member). A higher
// workspace role stays possible as a deliberate choice.
const defaultWorkspaceLevel = (orgLevel) => {
  if (orgLevel === LEVELS.VIEWER) return LEVELS.WORKSPACE_VIEWER;
  if (orgLevel === LEVELS.OPERATOR) return LEVELS.WORKSPACE_OPERATOR;
  return LEVELS.WORKSPACE_MEMBER;
};

// An Admin's or Owner's old seat can hold the organization's Owner level (15).
// It counts as Workspace Admin, the highest workspace role there is to pick.
const toWorkspaceLevel = (level) =>
  level == null ? null : Math.min(level, LEVELS.WORKSPACE_ADMIN);

// The role a loaded member has in a workspace, or null when they are not in it.
// The list of one workspace's members gives only the role they have there. An
// Admin or Owner is in every workspace through their organization role.
const heldWorkspaceLevel = (member, wsId, listedWorkspaceId) => {
  const id = String(wsId);
  const isListed = !member?.workspaces && id === String(listedWorkspaceId);
  const access = isListed
    ? member
    : member?.workspaces?.find((ws) => String(ws.workspace_id) === id);
  if (access?.ws_level != null) return toWorkspaceLevel(access.ws_level);
  return member?.org_level >= LEVELS.ADMIN ? LEVELS.WORKSPACE_ADMIN : null;
};

// The workspaces a Member, Operator or Viewer has now, each with its role. An
// Admin or Owner reaches every workspace through the organization role, so a
// demotion asks which ones to keep.
const currentWorkspaceLevels = (userData) => {
  const workspaces =
    userData?.org_level < LEVELS.ADMIN ? userData.workspaces || [] : [];
  return new Map(
    workspaces.map((ws) => [
      String(ws.workspace_id),
      toWorkspaceLevel(ws.ws_level),
    ]),
  );
};

// What Edit user info starts with: the person's access as it is. The role is
// empty while it differs between their workspaces.
const currentWorkspaceAccess = (userData) => {
  const current = currentWorkspaceLevels(userData);
  const levels = [...new Set(current.values())];
  return {
    workspaceIds: [...current.keys()],
    wsLevel_edit:
      levels.length > 1
        ? null
        : levels[0] ?? defaultWorkspaceLevel(userData?.org_level),
  };
};

const AllActionForm = ({
  openActionForm,
  onClose,
  userData,
  gridApi,
  workspaceId,
  showInviteLinks = false,
}) => {
  const theme = useTheme();
  const queryClient = useQueryClient();
  // Opt-in, for mounts with no member list behind them to read links off.
  const { isOSS, isSuccess: modeConfirmed } = useDeploymentMode();
  const revealInviteLinks = showInviteLinks && modeConfirmed && isOSS;
  const [inviteLinks, setInviteLinks] = useState(null);
  const [deliveryWarning, setDeliveryWarning] = useState("");
  // The request outlives a close, so the next open would show the old batch.
  const awaitingInviteRef = useRef(false);
  const { user, orgLevel: actorOrgLevel } = useAuthContext();
  const { usersList } = useUserManagementStore();
  // Note: usersList holds only the currently loaded grid page (after search/filters),
  // so hints are best-effort for loaded members; members on other pages are still
  // handled cleanly by the backend's already_members response.
  const existingOrgMembersByEmail = useMemo(() => {
    const map = new Map();
    (usersList || []).forEach((member) => {
      if (isExistingOrgMember(member)) {
        map.set(member.email.trim().toLowerCase(), member);
      }
    });
    return map;
  }, [usersList]);
  const existingOrgMemberEmails = useMemo(
    () => new Set(existingOrgMembersByEmail.keys()),
    [existingOrgMembersByEmail],
  );
  const pendingInviteEmails = useMemo(
    () =>
      new Set(
        (usersList || [])
          .filter(
            (member) =>
              member?.email &&
              !isExistingOrgMember(member) &&
              member.status !== "Deactivated" &&
              member.status !== "Expired",
          )
          .map((member) => member.email.trim().toLowerCase()),
      ),
    [usersList],
  );

  const isOwner =
    actorOrgLevel != null
      ? actorOrgLevel >= LEVELS.OWNER
      : user?.organization_role === "Owner";
  const isAdmin = actorOrgLevel != null ? actorOrgLevel >= LEVELS.ADMIN : false;

  // Filter org role options based on actor's level
  const filteredOrgRoleOptions = useMemo(() => {
    if (isOwner) return orgRoleOptions; // Owner sees all built-in org roles
    if (isAdmin) {
      // Admin sees Admin + Member + Operator + Viewer (equal or below own level)
      return orgRoleOptions.filter((opt) => opt.value <= LEVELS.ADMIN);
    }
    // WS Admin: org role is auto-set to Viewer, no dropdown needed
    return [];
  }, [isOwner, isAdmin]);

  // Fetch workspace list for the org
  const { data: workspacesData } = useWorkspacesList();
  const allWorkspaces = useMemo(
    () =>
      (workspacesData || []).map((ws) => ({
        id: String(ws.id),
        // A rename changes display_name only.
        name: ws.display_name || ws.name,
      })),
    [workspacesData],
  );

  // Invite form — default workspace role matches the initial org role so a
  // Viewer invite never silently grants Workspace Member write access.
  const initialInviteOrgLevel =
    isOwner || isAdmin ? undefined : LEVELS.VIEWER;
  const inviteForm = useForm({
    defaultValues: {
      emails: [],
      orgLevel: initialInviteOrgLevel,
      wsLevel:
        initialInviteOrgLevel === LEVELS.VIEWER
          ? LEVELS.WORKSPACE_VIEWER
          : LEVELS.WORKSPACE_MEMBER,
      workspaceIds: workspaceId ? [workspaceId] : [],
    },
    mode: "onChange",
    resolver: inviteFormSchema(pendingInviteEmails, existingOrgMemberEmails),
  });

  // Edit role form
  const editForm = useForm({
    defaultValues: {
      orgLevel: userData?.org_level ?? null,
      wsLevel: toWorkspaceLevel(userData?.ws_level),
      ...currentWorkspaceAccess(userData),
    },
    mode: "onChange",
    resolver: editRoleSchema,
  });

  // A workspace-member row omits grants; that is not an empty grant list.
  const resendWorkspaceGrants = useMemo(
    () =>
      Array.isArray(userData?.workspaces)
        ? userData.workspaces.map((ws) => ({
            workspace_id: String(ws.workspace_id),
            level: ws.ws_level,
          }))
        : null,
    [userData],
  );
  // For resend and edit: also the person's workspaces beyond the loaded list.
  const resendWorkspaceOptions = useMemo(() => {
    const options = new Map(allWorkspaces.map((ws) => [ws.id, ws]));
    (userData?.workspaces || []).forEach((ws) => {
      const id = String(ws.workspace_id);
      if (!options.has(id))
        options.set(id, { id, name: ws.workspace_name || id });
    });
    return Array.from(options.values());
  }, [allWorkspaces, userData]);

  // Resend/renew retains grants, and requires an explicit lower-role landing.
  const resendForm = useForm({
    defaultValues: {
      orgLevel: userData?.org_level ?? LEVELS.VIEWER,
      workspaceLevels: {},
      workspaceIds: [],
    },
    mode: "onChange",
  });
  const resendNeedsWorkspaces = resendForm.watch("orgLevel") < LEVELS.ADMIN;
  const resendWorkspaceIds = resendForm.watch("workspaceIds") || [];

  // Workspace role edit form
  const wsEditForm = useForm({
    defaultValues: {
      wsLevel: toWorkspaceLevel(userData?.ws_level),
    },
    mode: "onChange",
  });

  // Watch edit form org level for workspace selector logic
  const watchedEditOrgLevel = editForm.watch("orgLevel");
  const watchedEditWsLevel = editForm.watch("wsLevel_edit");

  // A new organization role brings its default workspace role with it; the
  // person's own organization role brings back the one they have.
  useEffect(() => {
    if (watchedEditOrgLevel == null) return;
    editForm.setValue(
      "wsLevel_edit",
      watchedEditOrgLevel === userData?.org_level
        ? currentWorkspaceAccess(userData).wsLevel_edit
        : defaultWorkspaceLevel(watchedEditOrgLevel),
    );
  }, [watchedEditOrgLevel, editForm, userData]);

  // Reset edit form when userData changes
  useEffect(() => {
    if (userData && openActionForm?.action === "edit-role") {
      editForm.reset({
        orgLevel: userData?.org_level ?? null,
        wsLevel: toWorkspaceLevel(userData?.ws_level),
        ...currentWorkspaceAccess(userData),
      });
    }
  }, [userData, openActionForm?.action, editForm]);

  // Reset ws edit form when userData changes
  useEffect(() => {
    if (userData && openActionForm?.action === "edit-ws-role") {
      wsEditForm.reset({
        wsLevel: toWorkspaceLevel(userData?.ws_level),
      });
    }
  }, [userData, openActionForm?.action, wsEditForm]);

  // Reset resend form when userData changes
  useEffect(() => {
    if (userData && openActionForm?.action === "resend-invite") {
      resendForm.reset({
        orgLevel: userData?.org_level ?? LEVELS.VIEWER,
        workspaceLevels: Object.fromEntries(
          (resendWorkspaceGrants || []).map((grant) => [
            grant.workspace_id,
            grant.level,
          ]),
        ),
        workspaceIds: (resendWorkspaceGrants || []).map(
          (grant) => grant.workspace_id,
        ),
      });
    }
  }, [userData, openActionForm?.action, resendForm, resendWorkspaceGrants]);

  const refetchData = () => {
    queryClient.invalidateQueries({ queryKey: ["user-detail"] });
    gridApi?.refreshServerSide?.({ purge: true });
  };

  const handleOnClose = () => {
    inviteForm.reset();
    editForm.reset();
    wsEditForm.reset();
    resendForm.reset();
    setInviteLinks(null);
    setDeliveryWarning("");
    awaitingInviteRef.current = false;
    onClose();
  };

  // ---------------------------------------------------------------
  // Mutations
  // ---------------------------------------------------------------

  // Invite (new RBAC endpoint)
  const { mutate: inviteMutate, isPending: isInvitePending } = useMutation({
    mutationFn: (data) => axios.post(endpoints.rbac.inviteCreate, data),
    onSuccess: (response, variables) => {
      const result = response?.data?.result;

      if (result?.delivery_failed?.length) {
        const warning = `Invitation saved, but email delivery failed for ${result.delivery_failed.length} recipient(s). Retry delivery from Members or copy an available invite link.`;
        setDeliveryWarning(warning);
        enqueueSnackbar(warning, { variant: "warning" });
        refetchData();
        if (revealInviteLinks && awaitingInviteRef.current) {
          setInviteLinks(normalizeInvites(result, variables?.emails));
        }
        return;
      }

      // Check if there are errors in the response
      if (result?.errors && result.errors.length > 0) {
        // Display all errors
        result.errors.forEach((error) => {
          enqueueSnackbar(error, { variant: "error" });
        });
        // Don't close form or refresh - let user try again
        return;
      }

      trackEvent(Events.workspaceSendInviteClicked, {
        [PropertyName.click]: "click",
        invite_count: variables?.emails?.length ?? 0,
        orgLevel: variables?.org_level,
      });
      refetchData();

      const invitedCount = result?.invited?.length || 0;
      const alreadyMemberCount = result?.already_members?.length || 0;

      const notifyExistingMembers = () =>
        existingMembersNotices(
          result.already_members,
          variables?.workspace_access,
          existingOrgMembersByEmail,
          workspaceId,
        ).forEach((notice) => enqueueSnackbar(...notice));

      if (revealInviteLinks && awaitingInviteRef.current) {
        if (alreadyMemberCount > 0) notifyExistingMembers();
        if (invitedCount > 0) {
          setInviteLinks(normalizeInvites(result, variables?.emails));
          return;
        }
        handleOnClose();
        return;
      }

      if (invitedCount > 0) {
        enqueueSnackbar(`Successfully invited ${invitedCount} user(s)`, {
          variant: "success",
        });
      }
      if (alreadyMemberCount > 0) notifyExistingMembers();
      handleOnClose();
    },
    // `error.result`: the interceptor rejects with the flattened body.
    meta: { errorHandled: true },
    onError: (error) => {
      enqueueSnackbar(error?.result || "Failed to send invite", {
        variant: "error",
      });
    },
  });

  // Edit role (new RBAC endpoint)
  const { mutate: updateRoleMutate, isPending: isRolePending } = useMutation({
    meta: { errorHandled: true },
    mutationFn: (data) => axios.post(endpoints.rbac.memberRoleUpdate, data),
    onSuccess: () => {
      enqueueSnackbar("User role updated", { variant: "info" });
      refetchData();
      handleOnClose();
    },
    onError: (error) => {
      enqueueSnackbar(error?.result || "Failed to update role", {
        variant: "error",
      });
    },
  });

  // Remove member (new RBAC endpoint)
  const { mutate: removeMemberMutate, isPending: isRemovePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) => axios.delete(endpoints.rbac.memberRemove, { data }),
      onSuccess: (response) => {
        notifyMemberRemoved(response);
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to remove member", {
          variant: "error",
        });
      },
    });

  // Update workspace role
  const { mutate: updateWsRoleMutate, isPending: isWsRolePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) =>
        axios.post(endpoints.rbac.workspaceMemberRoleUpdate(workspaceId), data),
      onSuccess: () => {
        enqueueSnackbar("Workspace role updated", { variant: "success" });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to update workspace role", {
          variant: "error",
        });
      },
    });

  // Remove from workspace
  const [showOrgRemoveConfirm, setShowOrgRemoveConfirm] = useState(false);
  // Removing someone from the organization needs an org Admin or Owner.
  const canRemoveFromOrganization =
    isOwner || isAdmin || user?.organization_role === "Admin";
  const onlyWorkspaceNotice = `This is ${userData?.name || userData?.email || "the member"}'s only workspace, so only an organization Admin or Owner can remove them.`;
  const { mutate: removeWsMemberMutate, isPending: isWsRemovePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) =>
        axios.delete(endpoints.rbac.workspaceMemberRemove(workspaceId), {
          data,
        }),
      onSuccess: () => {
        enqueueSnackbar("Member removed from workspace", {
          variant: "success",
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        const msg = error?.result || "";
        if (msg.includes("only workspace")) {
          setShowOrgRemoveConfirm(true);
        } else {
          enqueueSnackbar(msg || "Failed to remove from workspace", {
            variant: "error",
          });
        }
      },
    });

  // Offered after a renewal without a link; the form is closed by then.
  const sendInviteEmail = async (inviteId) => {
    try {
      await axios.post(endpoints.rbac.inviteResend, { invite_id: inviteId });
      enqueueSnackbar("Email sent.", { variant: "success" });
    } catch (error) {
      enqueueSnackbar(
        (!error?.attr && error?.result) || "The email could not be sent",
        { variant: "error" },
      );
    }
  };

  // Resend invite (new RBAC endpoint)
  const { mutate: resendInviteMutate, isPending: isResendPending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) => axios.post(endpoints.rbac.inviteResend, data),
      onSuccess: (response, sent) => {
        const result = response?.data?.result;
        enqueueSnackbar(result?.message || "Invitation updated", {
          variant: "success",
          // Without a link the email is this person's only way in.
          ...(result?.can_send_email === true && {
            autoHideDuration: 20000,
            action: (key) => (
              <Button
                color="inherit"
                size="small"
                onClick={() => {
                  closeSnackbar(key);
                  sendInviteEmail(sent.invite_id);
                }}
              >
                Send the email
              </Button>
            ),
          }),
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        // With `attr` the server's words are the name of a request field.
        const message = error?.attr
          ? "The server did not accept this change of the invitation. It may be older than this page."
          : error?.result;
        enqueueSnackbar(message || "Failed to resend invite", {
          variant: "error",
        });
      },
    });

  // Reactivate member (new RBAC endpoint)
  const { mutate: reactivateMutate, isPending: isReactivatePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) => axios.post(endpoints.rbac.memberReactivate, data),
      onSuccess: () => {
        enqueueSnackbar("Member reactivated successfully", {
          variant: "success",
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to reactivate member", {
          variant: "error",
        });
      },
    });

  // Cancel invite (new RBAC endpoint)
  const { mutate: cancelInviteMutate, isPending: isCancelPending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: (data) => axios.delete(endpoints.rbac.inviteCancel, { data }),
      onSuccess: () => {
        enqueueSnackbar("Invite cancelled", { variant: "success" });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to cancel invite", {
          variant: "error",
        });
      },
    });

  // Legacy mutations (kept for backward compat during transition)
  const { mutate: legacyResendInvite, isPending: isLegacyResendPending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: () =>
        axios.post(endpoints.workspace.resendInvite, { user_id: userData.id }),
      onSuccess: () => {
        enqueueSnackbar(`Invite resent to ${userData.name}`, {
          variant: "success",
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to resend invite", {
          variant: "error",
        });
      },
    });

  const { mutate: legacyRemoveInvite, isPending: isLegacyRemovePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: () =>
        axios.post(endpoints.workspace.deleteUser, { user_id: userData.id }),
      onSuccess: () => {
        enqueueSnackbar(`Invite removed for ${userData.name}`, {
          variant: "success",
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to remove invite", {
          variant: "error",
        });
      },
    });

  const { mutate: _legacyDeactivate, isPending: isLegacyDeactivatePending } =
    useMutation({
      meta: { errorHandled: true },
      mutationFn: () =>
        axios.post(endpoints.workspace.deactivate, { user_id: userData.id }),
      onSuccess: () => {
        enqueueSnackbar(`${userData.name}'s account deactivated`, {
          variant: "success",
        });
        refetchData();
        handleOnClose();
      },
      onError: (error) => {
        enqueueSnackbar(error?.result || "Failed to deactivate user", {
          variant: "error",
        });
      },
    });

  // ---------------------------------------------------------------
  // Form handlers
  // ---------------------------------------------------------------

  const handleInvite = (formData) => {
    const allExisting = areAllExistingOrgMembers(
      formData.emails,
      existingOrgMemberEmails,
    );
    const orgLevel = allExisting
      ? LEVELS.VIEWER
      : typeof formData.orgLevel === "number"
        ? formData.orgLevel
        : LEVELS.VIEWER;
    const defaultWsLevel = defaultWorkspaceLevel(orgLevel);
    const wsLevel = formData.wsLevel ?? defaultWsLevel;
    const workspaceIds = formData.workspaceIds || [];

    // A workspace that everyone on the list is already in is sent with the role
    // they have there, never with the one picked for the other workspaces.
    const invitedMembers = allExisting
      ? formData.emails.map((email) =>
          existingOrgMembersByEmail.get(formatItem(email)),
        )
      : [];
    const heldLevel = (wsId) => {
      const levels = invitedMembers.map((member) =>
        heldWorkspaceLevel(member, wsId, workspaceId),
      );
      return levels.length > 0 && levels.every((level) => level != null)
        ? Math.min(...levels)
        : null;
    };

    // Build workspace_access array
    const workspaceAccess =
      !allExisting && orgLevel >= LEVELS.ADMIN
        ? [] // Admin/Owner auto-access all workspaces
        : workspaceIds.map((wsId) => ({
            workspace_id: wsId,
            level: heldLevel(wsId) ?? wsLevel,
          }));

    awaitingInviteRef.current = true;
    inviteMutate({
      emails: formData.emails,
      org_level: orgLevel,
      workspace_access: workspaceAccess,
    });
  };

  const handleEditRole = (formData) => {
    const needsWorkspaces =
      openActionForm?.action === "edit-role" &&
      formData.orgLevel != null &&
      formData.orgLevel < LEVELS.ADMIN;

    // Require workspace selection for Member/Viewer
    if (
      needsWorkspaces &&
      (!formData.workspaceIds || formData.workspaceIds.length === 0)
    ) {
      editForm.setError("workspaceIds", {
        message: "Please select at least one workspace",
      });
      return;
    }

    const payload = {
      user_id: userData.id,
    };
    if (formData.orgLevel != null) {
      payload.org_level = formData.orgLevel;
    }
    // Org-level edits with a workspace selection use `workspace_access` as
    // the authoritative desired set. Sending `ws_level + workspace_id` from
    // the page's URL context alongside it creates a contradictory payload —
    // the backend ends up keeping the URL-context workspace active even if
    // the user excluded it from their selection.
    if (needsWorkspaces) {
      const current = currentWorkspaceLevels(userData);
      // Without a role picked for all, each workspace keeps its own.
      const access = formData.workspaceIds.map((wsId) => ({
        workspace_id: wsId,
        level:
          formData.wsLevel_edit ??
          current.get(wsId) ??
          defaultWorkspaceLevel(formData.orgLevel),
      }));
      // Omission keeps the stored access exactly, even if the row is stale.
      if (
        access.length !== current.size ||
        access.some((ws) => current.get(ws.workspace_id) !== ws.level)
      ) {
        payload.workspace_access = access;
      }
    } else if (formData.wsLevel != null && workspaceId) {
      payload.ws_level = formData.wsLevel;
      payload.workspace_id = workspaceId;
    }
    updateRoleMutate(payload);
  };

  const handleRemoveMember = () => {
    if (userData?.type === "invite") {
      cancelInviteMutate({ invite_id: userData.id });
    } else {
      removeMemberMutate({ user_id: userData.id });
    }
  };

  const handleResendInvite = (formData) => {
    if (userData?.type === "invite") {
      const payload = { invite_id: userData.id };
      if (formData?.orgLevel != null) {
        payload.org_level = formData.orgLevel;
      }
      if (formData.orgLevel < LEVELS.ADMIN) {
        const isDemotion = userData.org_level >= LEVELS.ADMIN;
        if (resendWorkspaceGrants === null) {
          // Never replace all grants with the current workspace's projection.
          if (isDemotion) {
            resendForm.setError("orgLevel", {
              message:
                "Use Organization Members to select workspace access before lowering this role.",
            });
            return;
          }
        } else {
          const grants = (formData.workspaceIds || []).map((id) => ({
            workspace_id: id,
            level: formData.workspaceLevels?.[id] ?? LEVELS.WORKSPACE_MEMBER,
          }));
          const grantsChanged =
            grants.length !== resendWorkspaceGrants.length ||
            grants.some(
              (grant) =>
                !resendWorkspaceGrants.some(
                  (original) =>
                    original.workspace_id === grant.workspace_id &&
                    original.level === grant.level,
                ),
            );
          if ((isDemotion || grantsChanged) && !grants.length) {
            resendForm.setError("workspaceIds", {
              message: "Please select at least one workspace",
            });
            return;
          }
          // Omission preserves the stored grants exactly, even if the row is stale.
          if (grantsChanged) payload.workspace_access = grants;
        }
      }
      if (modeConfirmed && isOSS) payload.send_email = false;
      resendInviteMutate(payload);
    } else {
      legacyResendInvite();
    }
  };

  const handleCancelInvite = () => {
    if (userData?.type === "invite") {
      cancelInviteMutate({ invite_id: userData.id });
    } else {
      legacyRemoveInvite();
    }
  };

  const handleEditWsRole = (formData) => {
    updateWsRoleMutate({
      user_id: userData.id,
      ws_level: formData.wsLevel,
    });
  };

  const handleRemoveWsMember = () => {
    removeWsMemberMutate({ user_id: userData.id });
  };

  const handleReactivateMember = () => {
    reactivateMutate({ user_id: userData.id });
  };

  // Watch org level to auto-disable ws fields and keep default workspace role
  // aligned (selecting Org Viewer defaults workspace role to Workspace Viewer).
  const rawWatchedInviteEmails = inviteForm.watch("emails");
  const watchedInviteEmails = useMemo(
    () => rawWatchedInviteEmails || [],
    [rawWatchedInviteEmails],
  );
  const watchedOrgLevel = inviteForm.watch("orgLevel");
  const watchedWsLevel = inviteForm.watch("wsLevel");
  const rawWatchedWorkspaceIds = inviteForm.watch("workspaceIds");
  const watchedWorkspaceIds = useMemo(
    () => rawWatchedWorkspaceIds || [],
    [rawWatchedWorkspaceIds],
  );
  const matchedExistingMembers = useMemo(
    () =>
      watchedInviteEmails
        .map((email) => {
          const member = existingOrgMembersByEmail.get(
            email.trim().toLowerCase(),
          );
          if (!member) return null;
          const heldSelected = watchedWorkspaceIds
            .map((wsId) => ({
              id: String(wsId),
              level: heldWorkspaceLevel(member, wsId, workspaceId),
              name: allWorkspaces.find((ws) => ws.id === String(wsId))?.name,
            }))
            .filter(({ level }) => level != null);
          return {
            email,
            orgLevel: member.org_level ?? LEVELS.VIEWER,
            roleLabel: getExistingMemberRoleLabel(member),
            heldSelected,
            inEverySelected:
              watchedWorkspaceIds.length > 0 &&
              heldSelected.length === watchedWorkspaceIds.length,
          };
        })
        .filter(Boolean),
    [
      watchedInviteEmails,
      watchedWorkspaceIds,
      existingOrgMembersByEmail,
      allWorkspaces,
      workspaceId,
    ],
  );
  const allSelectedAreExistingOrgMembers =
    watchedInviteEmails.length > 0 &&
    matchedExistingMembers.length === watchedInviteEmails.length;
  const isOrgAdminOrAbove =
    typeof watchedOrgLevel === "number" && watchedOrgLevel >= LEVELS.ADMIN;
  const showInviteWorkspaceFields =
    allSelectedAreExistingOrgMembers || !isOrgAdminOrAbove;
  // Everyone on the list is already in every selected workspace: there is no
  // workspace role to pick, as the invite changes none.
  const nobodyToAdd =
    allSelectedAreExistingOrgMembers &&
    matchedExistingMembers.every((member) => member.inEverySelected);
  // Existing members the picked workspace role would give more than their
  // organization role does.
  const elevatedExistingNames = matchedExistingMembers
    .filter(
      (member) =>
        showInviteWorkspaceFields &&
        !member.inEverySelected &&
        member.orgLevel < LEVELS.ADMIN &&
        (watchedWsLevel ?? 0) > member.orgLevel,
    )
    .map(({ email, roleLabel }) => `${email} (${roleLabel})`)
    .join(", ");
  const effectiveInviteLevel = isOrgAdminOrAbove
    ? watchedOrgLevel
    : Math.max(watchedOrgLevel ?? 0, watchedWsLevel ?? 0);
  const effectiveInviteLabel = isOrgAdminOrAbove
    ? orgLevelToString[watchedOrgLevel] || "Admin"
    : wsLevelToString[effectiveInviteLevel] ||
      orgLevelToString[effectiveInviteLevel] ||
      "Viewer";
  const hasElevatedWorkspaceRole =
    !isOrgAdminOrAbove &&
    watchedOrgLevel != null &&
    watchedWsLevel != null &&
    watchedWsLevel > watchedOrgLevel;

  // The workspace role to start from: the one that goes with the organization
  // role picked or, for a list of existing members, with the lowest one they
  // have. No organization role is asked for then.
  const pickedOrgDefault =
    typeof watchedOrgLevel === "number" && watchedOrgLevel < LEVELS.ADMIN
      ? defaultWorkspaceLevel(watchedOrgLevel)
      : null;
  const startingWsLevel = allSelectedAreExistingOrgMembers
    ? Math.min(
        pickedOrgDefault ?? LEVELS.WORKSPACE_MEMBER,
        ...matchedExistingMembers.map((member) =>
          defaultWorkspaceLevel(member.orgLevel),
        ),
      )
    : pickedOrgDefault;

  useEffect(() => {
    if (startingWsLevel != null) {
      inviteForm.setValue("wsLevel", startingWsLevel, {
        shouldValidate: true,
      });
    }
  }, [
    startingWsLevel,
    watchedOrgLevel,
    allSelectedAreExistingOrgMembers,
    inviteForm,
  ]);

  // Show workspace selector for Member/Viewer in org-level edit
  const showEditWorkspaceSelector =
    openActionForm?.action === "edit-role" &&
    watchedEditOrgLevel != null &&
    watchedEditOrgLevel < LEVELS.ADMIN;
  // A workspace role above the organization role is a deliberate grant: say so.
  const showWorkspaceGrantNote =
    showEditWorkspaceSelector &&
    watchedEditWsLevel != null &&
    watchedEditWsLevel > watchedEditOrgLevel;

  if (inviteLinks) {
    return (
      <InviteLinksResult
        open={Boolean(openActionForm)}
        invites={inviteLinks}
        onClose={handleOnClose}
        onInviteMore={() => {
          // Clear emails or the next submit re-invites the same batch.
          inviteForm.resetField("emails");
          setInviteLinks(null);
          setDeliveryWarning("");
        }}
      />
    );
  }

  return (
    <Box>
      {/* ============================================================ */}
      {/* INVITE USER */}
      {/* ============================================================ */}
      <ShowComponent
        condition={
          openActionForm?.action === "invite-user" ||
          openActionForm?.action === "invite-workspace-user"
        }
      >
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          showUserData={false}
          showRoleInfo
          title="Invite new users"
          formSection={
            <Box display="flex" flexDirection="column" gap={2}>
              {deliveryWarning && (
                <Typography role="alert" color="warning.main">
                  {deliveryWarning}
                </Typography>
              )}
              {/* Emails */}
              <Box>
                <Controller
                  name="emails"
                  control={inviteForm.control}
                  rules={emailRules}
                  render={({ field, fieldState }) => (
                    <ChipsInput
                      {...field}
                      // @ts-ignore
                      error={fieldState.error?.message || ""}
                      chipContainerStyle={{ minHeight: "52px !important" }}
                      chipStyle={{
                        backgroundColor: `${alpha(theme.palette.primary.main, 0.1)} !important`,
                        color: `${theme.palette.primary.main} !important`,
                      }}
                      setError={inviteForm.setError}
                      label={"Emails"}
                      placeholder={"Emails, comma separated"}
                      validateItem={isValidEmail}
                      formatItem={formatItem}
                      getErrorMessage={() => "Please enter a valid email"}
                    />
                  )}
                />
                {matchedExistingMembers.length > 0 && (
                  <Box
                    data-testid="existing-org-members-hints"
                    sx={{
                      mt: 1,
                      display: "flex",
                      flexDirection: "column",
                      gap: 0.75,
                    }}
                  >
                    {matchedExistingMembers.map(
                      ({ email, roleLabel, heldSelected }) => (
                        <Box
                          key={email}
                          sx={{
                            display: "flex",
                            alignItems: "center",
                            flexWrap: "wrap",
                            gap: 1,
                          }}
                        >
                          <Typography variant="caption" color="text.secondary">
                            {email}
                          </Typography>
                          <Chip
                            size="small"
                            label={`Already in org as ${roleLabel}`}
                            sx={{
                              bgcolor: "status.info.bg",
                              color: "status.info.fg",
                            }}
                          />
                          {heldSelected.map(({ id, level, name }) => (
                            <Chip
                              key={id}
                              size="small"
                              label={`${wsLevelToString[level]} in ${name || id}`}
                            />
                          ))}
                        </Box>
                      ),
                    )}
                  </Box>
                )}
              </Box>

              {/* Org Role dropdown — hidden for WS Admin or when only existing org members are selected */}
              {filteredOrgRoleOptions.length > 0 &&
                !allSelectedAreExistingOrgMembers && (
                  <FormSearchSelectFieldControl
                    control={inviteForm.control}
                    fieldName={"orgLevel"}
                    label="Organization role"
                    required
                    options={filteredOrgRoleOptions}
                    showClear={false}
                    size="small"
                    fullWidth
                  />
                )}
              {matchedExistingMembers.length > 0 && (
                <Typography
                  variant="body2"
                  color="text.secondary"
                  data-testid="existing-org-role-unchanged-note"
                >
                  {nobodyToAdd &&
                    "Everyone listed is already in the selected workspaces and keeps the role they have there. To change it, edit them on the Members page."}
                  {!nobodyToAdd &&
                    (showInviteWorkspaceFields
                      ? "Existing organization members keep their current organization role and will be added to the selected workspaces. Anyone already in one of them keeps the role they have there."
                      : "Existing organization members keep their current organization role. To change it, edit them on the Members page.")}
                </Typography>
              )}

              {/* WS Role dropdown — disabled when org role is Admin+ for new invitees */}
              {showInviteWorkspaceFields && !nobodyToAdd && (
                <FormSearchSelectFieldControl
                  control={inviteForm.control}
                  fieldName={"wsLevel"}
                  label="Workspace role"
                  options={wsRoleOptions}
                  showClear={false}
                  size="small"
                  fullWidth
                />
              )}

              {/* Workspace multi-select — hidden for Admin+ for new invitees */}
              {showInviteWorkspaceFields && (
                <Controller
                  name="workspaceIds"
                  control={inviteForm.control}
                  render={({ field, fieldState }) => (
                    <Autocomplete
                      multiple
                      size="small"
                      options={allWorkspaces}
                      getOptionLabel={(option) => option.name || ""}
                      getOptionKey={(option) => option.id}
                      value={allWorkspaces.filter((ws) =>
                        (field.value || []).includes(ws.id),
                      )}
                      onChange={(_, newValue) => {
                        field.onChange(newValue.map((ws) => ws.id));
                      }}
                      isOptionEqualToValue={(option, value) =>
                        option.id === value.id
                      }
                      renderTags={(value, getTagProps) =>
                        value.map((option, index) => (
                          <Chip
                            key={option.id}
                            label={option.name}
                            size="small"
                            sx={{
                              backgroundColor: theme.palette.primary.main,
                              ":hover": {
                                backgroundColor: theme.palette.primary.dark,
                              },
                            }}
                            {...getTagProps({ index })}
                          />
                        ))
                      }
                      renderInput={(params) => (
                        <TextField
                          {...params}
                          label="Workspaces"
                          placeholder="Select workspaces"
                          error={!!fieldState.error}
                          helperText={fieldState.error?.message}
                          required
                        />
                      )}
                    />
                  )}
                />
              )}
              {!allSelectedAreExistingOrgMembers && isOrgAdminOrAbove && (
                <Typography variant="body2" color="text.secondary">
                  Owner and Admin roles have automatic access to all workspaces.
                </Typography>
              )}
              {!allSelectedAreExistingOrgMembers &&
                !isOrgAdminOrAbove &&
                typeof watchedOrgLevel === "number" && (
                <Box
                  data-testid="invite-effective-access-preview"
                  sx={{
                    p: 1.25,
                    borderRadius: 1,
                    bgcolor: "action.hover",
                    border: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Typography variant="caption" color="text.secondary">
                    Effective access preview
                  </Typography>
                  <Typography variant="body2" color="text.primary">
                    Organization:{" "}
                    <strong>
                      {orgLevelToString[watchedOrgLevel] || "Member"}
                    </strong>{" "}
                    · Selected workspaces:{" "}
                    <strong>{effectiveInviteLabel}</strong>
                  </Typography>
                </Box>
              )}
              {!allSelectedAreExistingOrgMembers && hasElevatedWorkspaceRole && (
                <Alert
                  severity="warning"
                  data-testid="invite-role-elevation-warning"
                >
                  Effective permissions use the higher of the organization and
                  workspace roles. Inviting a{" "}
                  {orgLevelToString[watchedOrgLevel] || "Viewer"} as{" "}
                  {wsLevelToString[watchedWsLevel] || "Workspace Admin"} grants{" "}
                  {effectiveInviteLabel} permissions in the selected workspaces.
                </Alert>
              )}
              {elevatedExistingNames && (
                <Alert
                  severity="warning"
                  data-testid="existing-member-role-note"
                >
                  Effective permissions use the higher of the organization and
                  workspace roles. {elevatedExistingNames} will have{" "}
                  {wsLevelToString[watchedWsLevel]} permissions in the
                  workspaces they are added to.
                </Alert>
              )}
            </Box>
          }
          actionButton={
            <LoadingButton
              onClick={inviteForm.handleSubmit(handleInvite)}
              variant="contained"
              fullWidth
              color="primary"
              disabled={!inviteForm.formState.isValid}
              loading={isInvitePending}
            >
              Send Invite
            </LoadingButton>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* EDIT ROLE */}
      {/* ============================================================ */}
      <ShowComponent condition={openActionForm?.action === "edit-role"}>
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          title="Edit user info"
          showUserData
          showRoleInfo
          formSection={
            <Box display="flex" flexDirection="column" gap={2}>
              {/* Org Role */}
              <FormSearchSelectFieldControl
                control={editForm.control}
                fieldName={"orgLevel"}
                label="Organization role"
                options={
                  filteredOrgRoleOptions.length > 0
                    ? filteredOrgRoleOptions
                    : orgRoleOptions
                }
                showClear={false}
                size="small"
                fullWidth
                disabled={!isOwner && !isAdmin}
              />
              {/* WS Role — only shown in workspace-scoped view, hidden when workspace selector is active */}
              {workspaceId && !showEditWorkspaceSelector && (
                <FormSearchSelectFieldControl
                  control={editForm.control}
                  fieldName={"wsLevel"}
                  label="Workspace role"
                  options={wsRoleOptions}
                  showClear={false}
                  size="small"
                  fullWidth
                  disabled={
                    userData?.org_level != null &&
                    userData.org_level >= LEVELS.ADMIN
                  }
                />
              )}

              {/* Workspace access selector — shown when demoting Admin+ to Member/Viewer */}
              {showEditWorkspaceSelector && (
                <>
                  <FormSearchSelectFieldControl
                    control={editForm.control}
                    fieldName={"wsLevel_edit"}
                    label="Workspace role"
                    options={wsRoleOptions}
                    showClear={false}
                    size="small"
                    fullWidth
                  />
                  {showWorkspaceGrantNote && (
                    <Typography variant="body2" color="text.secondary">
                      This workspace role is above their organization role, so
                      they can still make changes in the selected workspaces.
                    </Typography>
                  )}
                  {watchedEditWsLevel == null && (
                    <Typography variant="body2" color="text.secondary">
                      Their role differs between workspaces and stays as it is.
                      A role picked here applies to every selected workspace.
                    </Typography>
                  )}
                  <Controller
                    name="workspaceIds"
                    control={editForm.control}
                    render={({ field, fieldState }) => (
                      <Autocomplete
                        multiple
                        size="small"
                        options={resendWorkspaceOptions}
                        getOptionLabel={(option) => option.name || ""}
                        getOptionKey={(option) => option.id}
                        value={resendWorkspaceOptions.filter((ws) =>
                          (field.value || []).includes(ws.id),
                        )}
                        onChange={(_, newValue) => {
                          field.onChange(newValue.map((ws) => ws.id));
                        }}
                        isOptionEqualToValue={(option, value) =>
                          option.id === value.id
                        }
                        renderTags={(value, getTagProps) =>
                          value.map((option, index) => (
                            <Chip
                              key={option.id}
                              label={option.name}
                              size="small"
                              sx={{ backgroundColor: "primary.main" }}
                              {...getTagProps({ index })}
                            />
                          ))
                        }
                        renderInput={(params) => (
                          <TextField
                            {...params}
                            label="Workspaces"
                            placeholder="Select workspaces to grant access"
                            error={!!fieldState.error}
                            helperText={fieldState.error?.message}
                            required
                          />
                        )}
                      />
                    )}
                  />
                  <Typography variant="body2" color="text.secondary">
                    Members, Operators and Viewers need explicit workspace
                    access. They lose access to every workspace not selected
                    here.
                  </Typography>
                </>
              )}
            </Box>
          }
          actionButton={
            <LoadingButton
              onClick={editForm.handleSubmit(handleEditRole)}
              variant="contained"
              fullWidth
              color="primary"
              loading={isRolePending}
            >
              Update
            </LoadingButton>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* REMOVE MEMBER (replaces deactivate) */}
      {/* ============================================================ */}
      <ShowComponent
        condition={
          openActionForm?.action === "remove-member" ||
          openActionForm?.action === "deactivate"
        }
      >
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          showUserData
          showRole
          title="Are you sure you want to remove this member?"
          formSection={
            canRemoveFromOrganization && userData?.type !== "invite" ? (
              <Typography variant="body2" color="text.primary">
                {MEMBER_GATEWAY_KEYS_WARNING}
              </Typography>
            ) : undefined
          }
          actionButton={
            <Box display="flex" gap={2}>
              <Button variant="outlined" onClick={handleOnClose}>
                Cancel
              </Button>
              <LoadingButton
                onClick={handleRemoveMember}
                variant="contained"
                color="error"
                loading={
                  isRemovePending ||
                  isCancelPending ||
                  isLegacyDeactivatePending
                }
              >
                Remove
              </LoadingButton>
            </Box>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* RESEND INVITE */}
      {/* ============================================================ */}
      <ShowComponent condition={openActionForm?.action === "resend-invite"}>
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          showUserData
          showRoleInfo
          title={
            modeConfirmed && isOSS
              ? "Renew invitation"
              : "Select role and resend invite"
          }
          formSection={
            <Box display="flex" flexDirection="column" gap={2}>
              <FormSearchSelectFieldControl
                control={resendForm.control}
                fieldName={"orgLevel"}
                label="Organization role"
                options={
                  filteredOrgRoleOptions.length > 0
                    ? filteredOrgRoleOptions
                    : orgRoleOptions
                }
                showClear={false}
                size="small"
                fullWidth
              />
              {resendNeedsWorkspaces &&
                (resendWorkspaceGrants !== null ? (
                  <>
                    <Controller
                      name="workspaceIds"
                      control={resendForm.control}
                      render={({ field, fieldState }) => (
                        <Autocomplete
                          multiple
                          size="small"
                          options={resendWorkspaceOptions}
                          getOptionLabel={(option) => option.name || ""}
                          getOptionKey={(option) => option.id}
                          value={resendWorkspaceOptions.filter((ws) =>
                            (field.value || []).includes(ws.id),
                          )}
                          onChange={(_, values) => {
                            const ids = values.map((ws) => ws.id);
                            ids.forEach((id) => {
                              if (
                                resendForm.getValues(`workspaceLevels.${id}`) ==
                                null
                              ) {
                                resendForm.setValue(
                                  `workspaceLevels.${id}`,
                                  LEVELS.WORKSPACE_MEMBER,
                                );
                              }
                            });
                            field.onChange(ids);
                          }}
                          isOptionEqualToValue={(option, value) =>
                            option.id === value.id
                          }
                          renderInput={(params) => (
                            <TextField
                              {...params}
                              label="Workspaces"
                              required
                              error={!!fieldState.error}
                              helperText={fieldState.error?.message}
                            />
                          )}
                        />
                      )}
                    />
                    {resendWorkspaceIds.map((id) => (
                      <FormSearchSelectFieldControl
                        key={id}
                        control={resendForm.control}
                        fieldName={`workspaceLevels.${id}`}
                        label={`${resendWorkspaceOptions.find((ws) => ws.id === id)?.name || id} role`}
                        options={wsRoleOptions}
                        showClear={false}
                        size="small"
                        fullWidth
                      />
                    ))}
                  </>
                ) : (
                  <Typography variant="body2" color="text.secondary">
                    Existing workspace access will be kept. To change workspace
                    access, use Organization Members.
                  </Typography>
                ))}
            </Box>
          }
          actionButton={
            <Box display="flex" gap={2}>
              <Button variant="outlined" onClick={handleOnClose}>
                Cancel
              </Button>
              <LoadingButton
                onClick={resendForm.handleSubmit(handleResendInvite)}
                variant="contained"
                color="primary"
                loading={isResendPending || isLegacyResendPending}
              >
                {modeConfirmed && isOSS ? "Renew invitation" : "Send"}
              </LoadingButton>
            </Box>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* CANCEL INVITE / REMOVE INVITE */}
      {/* ============================================================ */}
      <ShowComponent
        condition={
          openActionForm?.action === "cancel-invite" ||
          openActionForm?.action === "remove-invite"
        }
      >
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          showUserData
          showRole
          title="Are you sure you want to cancel this invite?"
          actionButton={
            <Box display="flex" gap={2}>
              <Button variant="outlined" onClick={handleOnClose}>
                Keep invite
              </Button>
              <LoadingButton
                onClick={handleCancelInvite}
                variant="contained"
                color="error"
                loading={isCancelPending || isLegacyRemovePending}
              >
                Cancel invite
              </LoadingButton>
            </Box>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* EDIT WORKSPACE ROLE */}
      {/* ============================================================ */}
      <ShowComponent condition={openActionForm?.action === "edit-ws-role"}>
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          title="Edit workspace role"
          showUserData
          showRoleInfo
          formSection={
            <Box display="flex" flexDirection="column" gap={2}>
              <FormSearchSelectFieldControl
                control={wsEditForm.control}
                fieldName={"wsLevel"}
                label="Workspace role"
                options={wsRoleOptions}
                showClear={false}
                size="small"
                fullWidth
                disabled={
                  userData?.org_level != null &&
                  userData.org_level >= LEVELS.ADMIN
                }
              />
              {userData?.org_level != null &&
                userData.org_level >= LEVELS.ADMIN && (
                  <Typography variant="body2" color="text.secondary">
                    This user is an org Admin or above and automatically has
                    Workspace Admin access.
                  </Typography>
                )}
            </Box>
          }
          actionButton={
            <LoadingButton
              onClick={wsEditForm.handleSubmit(handleEditWsRole)}
              variant="contained"
              fullWidth
              color="primary"
              loading={isWsRolePending}
              disabled={
                userData?.org_level != null &&
                userData.org_level >= LEVELS.ADMIN
              }
            >
              Update
            </LoadingButton>
          }
        />
      </ShowComponent>

      {/* ============================================================ */}
      {/* REMOVE FROM WORKSPACE */}
      {/* ============================================================ */}
      <ShowComponent condition={openActionForm?.action === "remove-ws-member"}>
        {showOrgRemoveConfirm && !canRemoveFromOrganization ? (
          <ActionForm
            open={Boolean(openActionForm)}
            onClose={() => {
              setShowOrgRemoveConfirm(false);
              handleOnClose();
            }}
            userData={userData}
            showUserData
            showRole
            title={onlyWorkspaceNotice}
            actionButton={
              <Box display="flex" gap={2}>
                <Button
                  variant="contained"
                  onClick={() => {
                    setShowOrgRemoveConfirm(false);
                    handleOnClose();
                  }}
                >
                  Close
                </Button>
                {/* The organization removal endpoint needs an org Admin or
                    Owner (IsOrganizationAdmin); the notice above says so. */}
                <LoadingButton variant="contained" color="error" disabled>
                  Remove from organization
                </LoadingButton>
              </Box>
            }
          />
        ) : showOrgRemoveConfirm ? (
          <ActionForm
            open={Boolean(openActionForm)}
            onClose={() => {
              setShowOrgRemoveConfirm(false);
              handleOnClose();
            }}
            userData={userData}
            showUserData
            showRole
            title="This is the user's only workspace. Removing them will also remove them from the organization entirely."
            formSection={
              <Typography variant="body2" color="text.primary">
                {MEMBER_GATEWAY_KEYS_WARNING}
              </Typography>
            }
            actionButton={
              <Box display="flex" gap={2}>
                <Button
                  variant="outlined"
                  onClick={() => {
                    setShowOrgRemoveConfirm(false);
                    handleOnClose();
                  }}
                >
                  Cancel
                </Button>
                <LoadingButton
                  onClick={() => {
                    removeMemberMutate({ user_id: userData.id });
                    setShowOrgRemoveConfirm(false);
                  }}
                  variant="contained"
                  color="error"
                  loading={isRemovePending}
                >
                  Remove from organization
                </LoadingButton>
              </Box>
            }
          />
        ) : (
          <ActionForm
            open={Boolean(openActionForm)}
            onClose={handleOnClose}
            userData={userData}
            showUserData
            showRole
            title="Are you sure you want to remove this member from the workspace?"
            actionButton={
              <Box display="flex" gap={2}>
                <Button variant="outlined" onClick={handleOnClose}>
                  Cancel
                </Button>
                <LoadingButton
                  onClick={handleRemoveWsMember}
                  variant="contained"
                  color="error"
                  loading={isWsRemovePending}
                >
                  Remove
                </LoadingButton>
              </Box>
            }
          />
        )}
      </ShowComponent>

      {/* ============================================================ */}
      {/* REACTIVATE MEMBER */}
      {/* ============================================================ */}
      <ShowComponent condition={openActionForm?.action === "reactivate-member"}>
        <ActionForm
          open={Boolean(openActionForm)}
          onClose={handleOnClose}
          userData={userData}
          showUserData
          showRole
          title="Reactivate this member?"
          formSection={
            <Typography variant="body2" color="text.secondary">
              {userData?.email} will regain access to their previously assigned
              workspaces.
            </Typography>
          }
          actionButton={
            <Box display="flex" gap={2}>
              <Button variant="outlined" onClick={handleOnClose}>
                Cancel
              </Button>
              <LoadingButton
                onClick={handleReactivateMember}
                variant="contained"
                color="primary"
                loading={isReactivatePending}
              >
                Reactivate
              </LoadingButton>
            </Box>
          }
        />
      </ShowComponent>
    </Box>
  );
};

export default AllActionForm;

AllActionForm.propTypes = {
  openActionForm: PropTypes.object,
  userData: PropTypes.object,
  onClose: PropTypes.func,
  gridApi: PropTypes.object,
  workspaceId: PropTypes.string,
  showInviteLinks: PropTypes.bool,
};
