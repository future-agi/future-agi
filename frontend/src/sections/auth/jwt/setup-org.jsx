import React, { useState, useEffect, useMemo, useCallback } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  IconButton,
  Button,
  Alert,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "src/components/snackbar";
import { LoadingButton } from "@mui/lab";
import axios, { endpoints } from "src/utils/axios";
import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";
import PropTypes from "prop-types";
import { paths } from "src/routes/paths";
import { FormSearchSelectFieldState } from "src/components/FromSearchSelectField";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { Controller, useForm, useFieldArray, useWatch } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { useAuthContext } from "src/auth/hooks";
import {
  BUILD_STEP,
  ORG_SETUP_STEP,
  isOrgSetupPending,
  isWaitlistGated,
  profilingStepIndex,
} from "src/auth/waitlist";
import { useRouter } from "src/routes/hooks";
import { DEFAULT_ROLES, ROLE_OPTIONS } from "./constants";
import { organizationSchema } from "./zodSchema";
import OnboardingProfileForm from "./onboarding-profile-form";
import OnboardingBuildStep from "./onboarding-build-step";
import { generateNameFromEmail, redirectAfterOrgSetup } from "./common";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import SvgColor from "src/components/svg-color";
import { useSearchParams } from "react-router-dom";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert as SgAlert,
  Button as SgButton,
  Dots,
  Head,
  Ic,
  LinkBtn,
  RHFField,
  Select as SgSelect,
  Tile,
  Wait,
} from "src/sections/auth/signal/parts";

// Role choices for the Signal invite rows, Owner listed once.
const SIGNAL_ROLE_OPTIONS = ROLE_OPTIONS.filter(
  (o, i, all) => all.findIndex((x) => x.value === o.value) === i,
);
const roleLabel = (value) =>
  SIGNAL_ROLE_OPTIONS.find((o) => o.value === value)?.label || value;

const MemberRow = React.memo(
  ({ member, index, editable = false, getStarted, control, onRemove }) => {
    const roleOptions = useMemo(() => {
      const isOwner = member.organization_role === "Owner";
      return isOwner
        ? [...ROLE_OPTIONS, { label: "Owner", value: "Owner" }]
        : ROLE_OPTIONS;
    }, [member.organization_role]);

    if (!editable) {
      return (
        <Stack
          direction="row"
          alignItems="center"
          sx={{
            position: "relative",
            gap: 2,
            width: "100%",
            pr: 5,
            pt: 0,
            mt: 2,
          }}
        >
          <TextField
            placeholder="Email"
            size="small"
            label="Email"
            value={member.email}
            disabled
            sx={{ flex: 1.8 }}
          />

          <FormSearchSelectFieldState
            size="small"
            label="Role"
            value={member.organization_role}
            disabled
            showClear={false}
            sx={{ flex: 1.5, minWidth: 110, borderRadius: 1 }}
            options={roleOptions}
          />
        </Stack>
      );
    }
    return (
      <Stack
        direction="row"
        alignItems="flex-start"
        sx={{
          position: "relative",
          gap: 2,
          width: "100%",
          pr: 5,
          pt: 0,
          mt: 2,
        }}
      >
        <FormTextFieldV2
          control={control}
          fieldName={`members.${index}.email`}
          label="Email"
          placeholder="Email"
          fieldType="text"
          size="small"
          sx={{ flex: 1.8 }}
          autoFocus={false}
        />

        <Controller
          name={`members.${index}.organization_role`}
          control={control}
          render={({ field }) => (
            <FormSearchSelectFieldState
              {...field}
              size="small"
              label="Role"
              showClear={false}
              sx={{ flex: 1.5, minWidth: 110, borderRadius: "4px" }}
              options={roleOptions}
            />
          )}
        />

        {member.organization_role !== "Owner" && (
          <IconButton
            className="remove-btn"
            onClick={() => onRemove(index)}
            sx={{
              position: "absolute",
              right: getStarted ? 0 : -10,
              color: "text.primary",
              cursor: "pointer",
              "&:hover": {
                backgroundColor: "transparent",
              },
            }}
          >
            <SvgColor
              height={18}
              width={18}
              src="/assets/icons/ic_delete.svg"
            />
          </IconButton>
        )}
      </Stack>
    );
  },
);

MemberRow.displayName = "MemberRow";
MemberRow.propTypes = {
  member: PropTypes.object.isRequired,
  index: PropTypes.number,
  editable: PropTypes.bool,
  getStarted: PropTypes.bool,
  control: PropTypes.object,
  onRemove: PropTypes.func,
};

const placeholderMembers = (seed) =>
  seed
    ? [{ email: "", name: "", organization_role: "Owner", disabled: false }]
    : [];

// Never seed on self-hosted: the member block is hidden there, so a seeded row
// with an empty email fails validation with nothing on screen to fix.
const useOrganizationInitialData = (isOwner, seedPlaceholderMember = true) => {
  const { enqueueSnackbar } = useSnackbar();
  const [isLoading, setIsLoading] = useState(isOwner);
  const [initialData, setInitialData] = useState(null);

  useEffect(() => {
    if (!isOwner) {
      setIsLoading(false);
      return undefined;
    }

    let cancelled = false;
    const fetchOrgDetails = async () => {
      setIsLoading(true);
      try {
        const response = await axios.get(endpoints.auth.create_org);
        if (cancelled) return;
        const orgDetails = response?.data?.result;

        const prefilledMembers =
          orgDetails.results.length > 0
            ? [...orgDetails.results].reverse().map((member) => ({
                email: member.email,
                name: member.name,
                organization_role: member.organization_role,
                disabled: true,
              }))
            : placeholderMembers(seedPlaceholderMember);

        setInitialData({
          orgName: orgDetails.org_name,
          isNew: Boolean(orgDetails.is_new),
          members: prefilledMembers,
        });
      } catch (error) {
        if (cancelled) return;
        enqueueSnackbar("Failed to fetch organization details", {
          variant: "error",
        });
        setInitialData({
          orgName: "",
          isNew: true,
          members: placeholderMembers(seedPlaceholderMember),
        });
      } finally {
        if (!cancelled) {
          setIsLoading(false);
        }
      }
    };

    fetchOrgDetails();
    return () => {
      cancelled = true;
    };
    // seedPlaceholderMember stays out: it flips once on self-hosted and would refetch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enqueueSnackbar, isOwner]);

  return { initialData, isLoading };
};

const SetupOrganization = ({ getStarted = false }) => {
  const queryClient = useQueryClient();
  const [inviteEmailWarnings, setInviteEmailWarnings] = useState([]);
  const [hasInviteErrors, setHasInviteErrors] = useState(false);
  // Sign-up only: the people just invited, shown on "Members added" before
  // the dashboard opens.
  const [addedMembers, setAddedMembers] = useState(null);
  const [addedOrgName, setAddedOrgName] = useState("");
  const [searchParams, setSearchParams] = useSearchParams();
  const activeStep = parseInt(searchParams.get("step") || "0", 10);

  const setActiveStep = useCallback(
    (newStep) => {
      const params = new URLSearchParams(searchParams);
      params.set("step", newStep.toString());
      setSearchParams(params, { replace: true });
    },
    [searchParams, setSearchParams],
  );
  const { enqueueSnackbar } = useSnackbar();
  const { user, refreshUser } = useAuthContext();
  const router = useRouter();
  const isOwner = user?.organization_role === "Owner";
  const gated = isWaitlistGated(user);
  const orgPending = isOrgSetupPending(user);
  const [profileError, setProfileError] = useState("");
  const [buildError, setBuildError] = useState(null);

  // Gated or org-pending users may only see the steps the server allows;
  // anything else (including a missing ?step) moves to the server's step.
  const serverStep = gated ? profilingStepIndex(user) : undefined;
  let allowedSteps = null;
  if (!getStarted && gated)
    allowedSteps = serverStep === BUILD_STEP ? [0, 1, BUILD_STEP] : [0, 1];
  else if (!getStarted && orgPending) allowedSteps = [ORG_SETUP_STEP];
  const leaveForWaitlist = !getStarted && gated && serverStep === undefined;
  const stepTarget = orgPending ? ORG_SETUP_STEP : serverStep;
  const stepAllowed =
    !allowedSteps ||
    (!leaveForWaitlist &&
      searchParams.has("step") &&
      allowedSteps.includes(activeStep));
  // Confirmed reads only — a failed deployment-info probe must not hide the
  // invite step from a cloud user.
  const { isOSS: ossMode, isSuccess: modeConfirmed } = useDeploymentMode();
  const isOSS = modeConfirmed && ossMode;
  // Where to land once org setup finishes — honor an internal `returnTo`
  // persisted in localStorage over the default dashboard page.
  const storedReturnTo = localStorage.getItem("redirectUrl");
  const returnTo = resolvePostLoginTarget(storedReturnTo, { isOSS: ossMode });
  const { initialData, isLoading: isFetchingInitialData } =
    useOrganizationInitialData(isOwner && !gated, !isOSS);

  const { data: invitesData, refetch: refetchInvites } = useQuery({
    queryKey: ["owner-org-invites"],
    queryFn: async () => {
      const response = await axios.get(endpoints.settings.teams.getMemberList, {
        params: { is_active: false },
      });
      return response;
    },
    enabled: isOwner && !gated,
    select: (d) => d?.data?.result,
  });

  const {
    data: userOnboardingData,
    isError: isOnboardingError,
    refetch: refetchOnboarding,
  } = useQuery({
    queryKey: ["user-role-goals"],
    queryFn: async ({ signal }) => {
      const response = await axios.get(endpoints.auth.user_onboarding_info, {
        signal,
      });
      return response;
    },
    enabled: !getStarted,
    select: (d) => d?.data?.result,
    // The step shows its own error state with Retry instead of a toast.
    meta: { errorHandled: true },
  });

  useEffect(() => {
    if (stepAllowed) return;
    if (leaveForWaitlist) router.replace(paths.auth.jwt.waitlist);
    else setActiveStep(stepTarget);
  }, [stepAllowed, leaveForWaitlist, stepTarget, router, setActiveStep]);

  // Gated users only: route from the refreshed server step, never a constant.
  const routeAfterRefresh = (fresh) => {
    if (!isWaitlistGated(fresh)) {
      setActiveStep(ORG_SETUP_STEP);
      return;
    }
    const next = profilingStepIndex(fresh);
    if (next === undefined) router.replace(paths.auth.jwt.waitlist);
    else setActiveStep(next);
  };

  const { mutate: saveUserData, isPending: isSavingUserData } = useMutation({
    mutationFn: async (data) => {
      return await axios.post(endpoints.auth.user_onboarding_info, data);
    },
    meta: {
      errorHandled: true,
    },
    onSuccess: async (data, variables) => {
      // An in-flight read must not overwrite the saved profile on a later mount.
      await queryClient.cancelQueries({ queryKey: ["user-role-goals"] });
      const savedProfile = data.data.result.data;
      // Gated users keep their saved build answers for the step-3 prefill.
      const previous = gated
        ? queryClient.getQueryData(["user-role-goals"])?.data?.result
        : null;
      queryClient.setQueryData(["user-role-goals"], {
        data: {
          result: {
            ...(previous && {
              building: previous.building,
              stage: previous.stage,
              needed_by: previous.needed_by,
            }),
            ...savedProfile,
            completed: Boolean(savedProfile.role && savedProfile.goals.length),
          },
        },
      });
      enqueueSnackbar("Profile updated successfully", { variant: "success" });
      const provider = localStorage.getItem("signupProvider");
      // Only a listed role is sent by name; any other role is reported as a flag.
      const roleIsCustom = !DEFAULT_ROLES.includes(variables?.role);
      trackEvent(Events.signUpCompleted, {
        [PropertyName.email]: user?.email,
        ...(roleIsCustom ? {} : { [PropertyName.role]: variables?.role }),
        role_is_custom: roleIsCustom,
        [PropertyName.goals]: variables?.goals,
        [PropertyName.method]: provider,
      });
      localStorage.removeItem("signupProvider");
      if (gated) {
        let fresh;
        try {
          fresh = await refreshUser();
        } catch {
          setProfileError("Couldn't continue. Try again.");
          return;
        }
        routeAfterRefresh(fresh);
        return;
      }
      if (isOwner) {
        setActiveStep(2);
      } else {
        // Non-owners (invited users) should go straight to dashboard
        // They're already part of an org, no need for additional onboarding
        if (returnTo) {
          localStorage.setItem("initial-render", "done");
        }
        localStorage.removeItem("redirectUrl");
        window.location.href = returnTo || paths.dashboard.develop;
      }
    },
    onError: (error) => {
      enqueueSnackbar(error?.message || "Failed to save profile", {
        variant: "error",
      });
    },
  });
  // Gated role step: a quiet role-only save so the server can resume at goals.
  // A failure is ignored; save 1 sends the role again.
  const { mutate: saveRoleOnly } = useMutation({
    mutationFn: (role) =>
      axios.post(endpoints.auth.user_onboarding_info, { role }),
    meta: { errorHandled: true },
  });

  // Role plus the build answers, never goals: resending goals would re-stamp
  // onboarding completion.
  const { mutate: saveBuildData, isPending: isSavingBuildData } = useMutation({
    mutationFn: (build) =>
      axios.post(endpoints.auth.user_onboarding_info, {
        role: userOnboardingData?.role,
        building: build.building.trim(),
        stage: build.stage,
        needed_by: build.needed_by,
      }),
    meta: { errorHandled: true },
    onSuccess: async (_data, build) => {
      await queryClient.cancelQueries({ queryKey: ["user-role-goals"] });
      queryClient.setQueryData(["user-role-goals"], (old) =>
        old
          ? {
              ...old,
              data: {
                ...old.data,
                result: {
                  ...old.data?.result,
                  building: build.building.trim(),
                  stage: build.stage,
                  needed_by: build.needed_by,
                },
              },
            }
          : old,
      );
      let fresh;
      try {
        fresh = await refreshUser();
      } catch {
        // The waitlist screen re-reads the user itself.
        router.replace(paths.auth.jwt.waitlist);
        return;
      }
      if (isWaitlistGated(fresh)) router.replace(paths.auth.jwt.waitlist);
      else setActiveStep(ORG_SETUP_STEP);
    },
    onError: async (err) => {
      // Re-read first: a user released mid-flow goes on to org setup.
      let fresh = null;
      try {
        fresh = await refreshUser();
      } catch {
        // Keep the error below.
      }
      if (fresh && !isWaitlistGated(fresh)) {
        setActiveStep(ORG_SETUP_STEP);
        return;
      }
      // Field errors come only from details; the message carries a field prefix.
      const fields = {};
      ["building", "stage", "needed_by"].forEach((name) => {
        const message = err?.details?.[name]?.[0];
        if (typeof message === "string" && message) fields[name] = message;
      });
      setBuildError(
        Object.keys(fields).length
          ? { fields }
          : { message: "Couldn't save your answers. Try again." },
      );
    },
  });

  const orgForm = useForm({
    resolver: zodResolver(organizationSchema),
    mode: "onChange",
    defaultValues: {
      orgName: "",
      members: [
        {
          email: "",
          name: "",
          organization_role: "Owner",
          disabled: false,
        },
      ],
    },
  });

  const { setError } = orgForm;

  const { fields, append, remove } = useFieldArray({
    control: orgForm.control,
    name: "members",
  });
  const memberToadd = useWatch({
    control: orgForm.control,
    name: "members",
  });
  useEffect(() => {
    if (initialData) {
      orgForm.reset(initialData);
    }
  }, [initialData, orgForm]);

  // When an owner with a completed profile lands on bare /auth/jwt/setup-org
  // (no explicit ?step=) before confirming the organization name (either blank
  // or still carrying the default email-domain name with is_new=true), route
  // directly to step 2 with the current name pre-filled.
  useEffect(() => {
    if (getStarted || !isOwner || gated) return;
    if (searchParams.has("step")) return;
    if (!userOnboardingData?.completed) return;
    const orgNameBlank =
      !initialData || String(initialData.orgName || "").trim() === "";
    if (!initialData || (!initialData.isNew && !orgNameBlank)) return;
    setActiveStep(2);
  }, [
    getStarted,
    isOwner,
    gated,
    searchParams,
    userOnboardingData?.completed,
    initialData,
    setActiveStep,
  ]);

  const addMember = useCallback(() => {
    append({
      email: "",
      name: "",
      organization_role: "Member",
      disabled: false,
    });
  }, [append, getStarted, memberToadd?.length, enqueueSnackbar]);

  const removeMember = useCallback(
    (index) => {
      remove(index);
    },
    [remove],
  );

  const { prefilledMembers, newMembers } = useMemo(() => {
    const prefilled = fields.filter((field) => field.disabled);
    const newOnes = fields.filter((field) => !field.disabled);
    return { prefilledMembers: prefilled, newMembers: newOnes };
  }, [fields]);

  // Setup is finished: same storage writes as before the "Members added"
  // screen existed, done the moment setup succeeds.
  const markSetupDone = () => {
    if (returnTo) {
      localStorage.setItem("initial-render", "done");
    }
    localStorage.removeItem("redirectUrl");
  };
  const continueToDashboard = () => {
    markSetupDone();
    redirectAfterOrgSetup(returnTo || paths.dashboard.getstarted);
  };

  const mergeInviteWarnings = (members = []) =>
    Array.from(
      new Map(
        [
          ...inviteEmailWarnings,
          ...members.filter((member) => member.invite_email_warning),
        ].map((member) => [member.id, member]),
      ).values(),
    );

  const { mutate: createOrg, isPending: isCreating } = useMutation({
    mutationFn: async (data) => {
      const membersToSend = data.members
        .map((m, i) => ({ ...m, originalIndex: i }))
        .filter((m) => !m.disabled && m.email.trim())
        .map((m) => ({
          index: m.originalIndex,
          email: m.email,
          name: m.name || generateNameFromEmail(m.email),
          organization_role: m.organization_role,
        }));

      const payload = {
        org_name: data.orgName,
        members: membersToSend,
      };

      const response = await axios.post(
        endpoints.settings.teams.inviteMember,
        payload,
      );

      if (response.status === 200 || response.status === 201) {
        const members = response.data?.result?.created_members || [];
        if (mergeInviteWarnings(members).length === 0) {
          const message =
            members.length === 0
              ? "Organization Setup Successfully."
              : "Invite sent successfully.";
          enqueueSnackbar(message, { variant: "success" });
        }
      } else {
        const errors = response.data?.result?.errors;
        if (Array.isArray(errors) && errors.length > 0) {
          errors.forEach((error, index) => {
            enqueueSnackbar(error.error, {
              variant: "error",
              key: `error-${index}`,
            });
          });
        } else {
          enqueueSnackbar(
            response.data?.result?.errors || "Something went wrong.",
            { variant: "error" },
          );
        }
      }
      return response;
    },
    meta: { errorHandled: true },

    onSuccess: (response, variables) => {
      refetchInvites();
      const membersToTrack = variables?.members?.filter(
        (m) => !m?.disabled && m?.email?.trim(),
      );

      trackEvent(Events.setupOrganizationClicked, {
        [PropertyName.click]: true,
        members_added: membersToTrack.length,
        roles_assigned: [
          ...new Set(membersToTrack.map((m) => m?.organization_role)),
        ],
      });

      trackEvent(Events.pageView, {
        [PropertyName.click]: {
          members_added: membersToTrack?.length,
          roles_assigned: [
            ...new Set(membersToTrack.map((m) => m?.organization_role)),
          ],
          create_org_clicked: true,
        },
        [PropertyName.count]: membersToTrack.length,
      });

      orgForm.reset();

      setHasInviteErrors(false);
      const warnings = mergeInviteWarnings(
        response.data?.result?.created_members,
      );
      setAddedOrgName(variables?.orgName || "");
      if (warnings.length > 0) {
        // A hard redirect would erase a toast before the user can act on it.
        setInviteEmailWarnings(warnings);
      } else if (!getStarted) {
        if (membersToTrack?.length) {
          markSetupDone();
          setAddedMembers(membersToTrack);
        } else continueToDashboard();
      }
    },

    onError: (error) => {
      const result = error?.result;
      const apiErrors = result?.errors || [];
      const members = orgForm.getValues("members");
      setInviteEmailWarnings(mergeInviteWarnings(result?.created_members));
      setHasInviteErrors(true);
      if (!apiErrors.length) {
        enqueueSnackbar(result?.message || result || "Something went wrong.", {
          variant: "error",
        });
        return;
      }

      const hasMemberErrors = apiErrors.some(
        (err) => err?.email || typeof err?.index === "number",
      );

      if (hasMemberErrors) {
        queryClient.invalidateQueries({ queryKey: ["owner-org-invites"] });

        const errorEmails = apiErrors
          .map((err) => err.email?.trim().toLowerCase())
          .filter(Boolean);
        const remainingMembers = members.filter((member) => {
          const isDisabled = member.disabled;
          const hasError = errorEmails.includes(
            member.email.trim().toLowerCase(),
          );
          return isDisabled || hasError;
        });

        orgForm.setValue("members", remainingMembers);

        setTimeout(() => {
          apiErrors.forEach((err) => {
            const memberIndex = remainingMembers.findIndex(
              (m) =>
                m.email.trim().toLowerCase() ===
                (err.email || "").trim().toLowerCase(),
            );

            if (memberIndex !== -1) {
              setError(`members.${memberIndex}.email`, {
                type: "manual",
                message: err.error || "Invalid member email",
              });
            }
          });
        }, 0);

        enqueueSnackbar(
          result?.message ||
            "Some members could not be added. Correct the errors and try again.",
          { variant: "error" },
        );
      } else {
        apiErrors.forEach((err, index) => {
          enqueueSnackbar(err.error || "Something went wrong", {
            variant: "error",
            key: `error-${index}`,
          });
        });
      }
    },
  });

  const handleOrgSubmit = orgForm.handleSubmit((data) => {
    const processedData = {
      ...data,
      members: data?.members.map((member) => ({
        ...member,
        name: member.name || generateNameFromEmail(member.email),
      })),
    };
    createOrg(processedData);
  });
  const renderInviteWarnings = () => (
    <Stack spacing={2}>
      <Typography variant="subtitle1">Members added</Typography>
      {inviteEmailWarnings.map((member) => (
        <Alert severity="warning" key={member.id}>
          <strong>{member.email}</strong>: {member.invite_email_warning}
        </Alert>
      ))}
      {!hasInviteErrors && (
        <Button
          variant="contained"
          onClick={
            getStarted ? () => setInviteEmailWarnings([]) : continueToDashboard
          }
        >
          {getStarted ? "Done" : "Continue to dashboard"}
        </Button>
      )}
    </Stack>
  );

  const renderOrgSetup = () => (
    <Box>
      <form onSubmit={handleOrgSubmit} style={{ width: "100%" }}>
        <Stack spacing={2} sx={{ mx: "auto", pb: getStarted ? "16px" : "0" }}>
          {hasInviteErrors &&
            inviteEmailWarnings.length > 0 &&
            renderInviteWarnings()}
          {!getStarted && (
            <FormTextFieldV2
              control={orgForm.control}
              fieldName="orgName"
              label="Organization Name"
              placeholder="Add organization name"
              fieldType="text"
              size="small"
              fullWidth
              sx={{
                "& .MuiOutlinedInput-root": {
                  borderRadius: "4px",
                  bgcolor: "background.paper",
                },
              }}
            />
          )}

          {/* Hidden on self-hosted: invites need email delivery, so teammates
              are added later from inside the product. */}
          {!isOSS && (
            <>
              <Typography variant="m2" fontWeight="fontWeightMedium">
                Invite people to collaborate in Future AGI
              </Typography>

              <Box
                sx={{
                  width: "100%",
                  height: getStarted ? "250px" : "220px",
                  bgcolor: "background.paper",
                  overflowY: "auto",
                  scrollbarWidth: "none",
                  scrollBehavior: "auto",
                  "&::-webkit-scrollbar": {
                    display: "none",
                  },
                  msOverflowStyle: "none",
                }}
              >
                {/* Prefilled members */}
                {prefilledMembers.length > 0 && (
                  <Box mt={2}>
                    {prefilledMembers.map((member) => {
                      const originalIndex = fields.findIndex(
                        (f) => f.id === member.id,
                      );
                      return (
                        <MemberRow
                          key={member.id}
                          member={member}
                          index={originalIndex}
                          getStarted={getStarted}
                          editable={false}
                          control={orgForm.control}
                        />
                      );
                    })}
                  </Box>
                )}

                {/* Invited members from API */}
                {invitesData?.results?.length > 0 && (
                  <Box mt={2}>
                    {invitesData.results.map((member) => (
                      <MemberRow
                        key={`invite-${member.id}`}
                        member={member}
                        getStarted={getStarted}
                        editable={false}
                      />
                    ))}
                  </Box>
                )}

                {newMembers.map((member) => {
                  const originalIndex = fields.findIndex(
                    (f) => f.id === member.id,
                  );
                  return (
                    <Box mt={2} key={member.id}>
                      <MemberRow
                        member={member}
                        index={originalIndex}
                        getStarted={getStarted}
                        editable
                        control={orgForm.control}
                        onRemove={removeMember}
                        errors={
                          orgForm.formState.errors.members?.[originalIndex]
                        }
                      />
                    </Box>
                  );
                })}

                <Box sx={{ mt: 2 }}>
                  <Typography
                    variant={getStarted ? "body2" : "s1.2"}
                    sx={{
                      color: "primary.main",
                      cursor: "pointer",
                      display: "inline-flex",
                      alignItems: "center",
                      border: "1px solid",
                      borderColor: "primary.main",
                      borderRadius: getStarted ? 1 : 0.5,
                      padding: "4px 10px",
                      transition: "all 0.2s",
                      fontWeight: !getStarted && 500,
                      "&:hover": { bgcolor: "action.hover" },
                    }}
                    onClick={addMember}
                    disable={!getStarted && memberToadd?.length > 3}
                  >
                    <SvgColor
                      src="/assets/icons/ic_add.svg"
                      width={14}
                      height={14}
                      sx={{ mr: 1 }}
                    />

                    {getStarted ? "Add members" : "Add"}
                  </Typography>
                </Box>
              </Box>
            </>
          )}

          <LoadingButton
            size="large"
            fullWidth
            type="submit"
            color="primary"
            variant="contained"
            loading={isFetchingInitialData || isCreating}
            sx={{
              mx: getStarted && "auto",
              maxWidth: "100%",
            }}
          >
            Continue
          </LoadingButton>

          {/* {!getStarted && (
            <Typography
              textAlign="center"
              onClick={() => {
                router.push(paths.dashboard.getstarted);
              }}
              sx={{
                cursor: isCreating ? "not-allowed" : "pointer",
                opacity: isCreating ? 0.6 : 1,
                width: "414px",
              }}
              color="primary.main"
              fontSize={"11px"}
              fontWeight="fontWeightMedium"
            >
              Skip for now
            </Typography>
          )} */}
        </Stack>
      </form>
    </Box>
  );

  if (getStarted) {
    return inviteEmailWarnings.length > 0 && !hasInviteErrors
      ? renderInviteWarnings()
      : renderOrgSetup();
  }

  // ---------------- Signal sign-up screens (the auth page) ----------------

  const warningAlerts = inviteEmailWarnings.map((member) => (
    <SgAlert kind="warn" key={member.id}>
      <b>{member.email}</b>: {member.invite_email_warning}
    </SgAlert>
  ));

  const membersAddedHead = (
    <Head
      title="Invites sent"
      sub={`They’ll get an email to join ${addedOrgName || "your organization"}.`}
    />
  );

  const renderSignalMembersAdded = () => (
    <>
      {membersAddedHead}
      <div className="sg-list">
        {addedMembers.map((m) => (
          <div className="sg-list-r" key={m.email}>
            <span className="grow">
              {m.email} · {roleLabel(m.organization_role)}
            </span>
            <span className="sg-badge neu">Invited</span>
          </div>
        ))}
      </div>
      <SgButton onClick={continueToDashboard}>
        Continue to dashboard {Ic.arrow(14)}
      </SgButton>
    </>
  );

  const renderSignalWarnings = () => (
    <>
      <Head
        title="Some invites weren’t emailed"
        sub="The members were added, but these emails didn’t go out."
      />
      {warningAlerts}
      {!hasInviteErrors && (
        <SgButton onClick={continueToDashboard}>
          Continue to dashboard {Ic.arrow(14)}
        </SgButton>
      )}
    </>
  );

  const readOnlyRow = (key, email, role) => (
    <div className="sg-inv" key={key}>
      <div className="sg-input ro">
        <input value={email} readOnly disabled aria-label="Email" />
      </div>
      <div className="sg-input ro">
        <input value={roleLabel(role)} readOnly disabled aria-label="Role" />
      </div>
      <span />
    </div>
  );

  const renderSignalOrgSetup = () => (
    <form
      onSubmit={handleOrgSubmit}
      className="sg-body"
      style={{ animation: "none" }}
    >
      {hasInviteErrors && inviteEmailWarnings.length > 0 && warningAlerts}
      <RHFField
        control={orgForm.control}
        name="orgName"
        label="Organization name"
        placeholder="Add organization name"
      />
      {/* Hidden on self-hosted: invites need email delivery, so teammates
          are added later from inside the product. */}
      {!isOSS && (
        <div className="sg-field">
          <div className="sg-label">
            <span>Invite people to collaborate in Future AGI</span>
          </div>
          <div className="sg-inv-scroll">
            {prefilledMembers.map((member) =>
              readOnlyRow(member.id, member.email, member.organization_role),
            )}
            {(invitesData?.results || []).map((member) =>
              readOnlyRow(
                `invite-${member.id}`,
                member.email,
                member.organization_role,
              ),
            )}
            {newMembers.map((member) => {
              const index = fields.findIndex((f) => f.id === member.id);
              const err =
                orgForm.formState.errors.members?.[index]?.email?.message;
              return (
                <React.Fragment key={member.id}>
                  <div className="sg-inv">
                    <Controller
                      name={`members.${index}.email`}
                      control={orgForm.control}
                      render={({ field }) => (
                        <div className={`sg-input ${err ? "err" : ""}`}>
                          <input
                            {...field}
                            value={field.value ?? ""}
                            placeholder="Email"
                            aria-label="Email"
                            aria-invalid={err ? true : undefined}
                            autoComplete="off"
                          />
                        </div>
                      )}
                    />
                    <Controller
                      name={`members.${index}.organization_role`}
                      control={orgForm.control}
                      render={({ field }) => (
                        <SgSelect
                          ariaLabel="Role"
                          value={field.value}
                          options={SIGNAL_ROLE_OPTIONS}
                          onChange={field.onChange}
                        />
                      )}
                    />
                    {member.organization_role !== "Owner" ? (
                      <button
                        type="button"
                        className="sg-icon-btn"
                        aria-label="Remove"
                        onClick={() => removeMember(index)}
                      >
                        {Ic.trash(14)}
                      </button>
                    ) : (
                      <span />
                    )}
                  </div>
                  {err && <div className="sg-help err sg-inv-err">{err}</div>}
                </React.Fragment>
              );
            })}
          </div>
          <div>
            <LinkBtn onClick={addMember}>
              <span aria-hidden="true">+</span>
              <span>Add</span>
            </LinkBtn>
          </div>
        </div>
      )}
      <SgButton
        type="submit"
        busy={isFetchingInitialData || isCreating}
        busyLabel={isCreating ? "Saving" : "Loading"}
      >
        Continue
      </SgButton>
    </form>
  );

  const renderSignalTeam = () => {
    if (!isOwner) return null;
    let body = renderSignalOrgSetup();
    if (addedMembers) body = renderSignalMembersAdded();
    else if (inviteEmailWarnings.length > 0 && !hasInviteErrors)
      body = renderSignalWarnings();
    else
      body = (
        <>
          <Head
            title="Collaborate with your team"
            sub={
              isOSS
                ? "Name your organization. Invite people later from Settings."
                : "Make the collaboration seamless."
            }
          />
          {body}
        </>
      );
    return body;
  };

  const isBuildStep = gated && activeStep === BUILD_STEP;
  const renderSignalProfile = () => {
    if (activeStep !== 0 && activeStep !== 1 && !isBuildStep) return null;
    if (userOnboardingData) {
      if (isBuildStep) {
        return (
          <OnboardingBuildStep
            initialData={userOnboardingData}
            onSubmit={(values) => {
              setBuildError(null);
              saveBuildData(values);
            }}
            busy={isSavingBuildData}
            onBack={() => setActiveStep(1)}
            serverError={buildError}
          />
        );
      }
      return (
        <>
          {profileError && activeStep === 1 && (
            <SgAlert>{profileError}</SgAlert>
          )}
          <OnboardingProfileForm
            initialData={userOnboardingData}
            activeStep={activeStep}
            setActiveStep={setActiveStep}
            saveUserData={(data) => {
              setProfileError("");
              saveUserData(data);
            }}
            isSavingUserData={isSavingUserData}
            onRoleContinue={gated ? (role) => saveRoleOnly(role) : undefined}
          />
        </>
      );
    }
    if (isOnboardingError) {
      return (
        <>
          <Tile>{Ic.alert(20)}</Tile>
          <Head
            title="Couldn't load your profile"
            sub="Retry to choose your role and goals."
          />
          <SgButton variant="secondary" onClick={() => refetchOnboarding()}>
            Retry
          </SgButton>
        </>
      );
    }
    return (
      <div role="progressbar" aria-label="Loading your profile">
        <Wait title="Loading your profile" />
      </div>
    );
  };

  return (
    <AuthSignalLayout
      mode="signup"
      stepKey={`${activeStep}-${addedMembers ? "added" : ""}-${inviteEmailWarnings.length}`}
    >
      <Dots n={isOwner ? 3 : 2} at={Math.min(activeStep, isOwner ? 2 : 1)} />
      {stepAllowed ? (
        <>
          {renderSignalProfile()}
          {activeStep >= 2 && !gated && renderSignalTeam()}
        </>
      ) : (
        <Wait title="Loading your profile" />
      )}
    </AuthSignalLayout>
  );
};

SetupOrganization.propTypes = {
  getStarted: PropTypes.bool,
};

export default SetupOrganization;
