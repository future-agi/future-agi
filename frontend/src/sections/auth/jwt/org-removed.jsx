import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useSnackbar } from "src/components/snackbar";
import axiosInstance, { endpoints } from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import { paths } from "src/routes/paths";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Field,
  Head,
  Ic,
  Tile,
} from "src/sections/auth/signal/parts";
import logger from "src/utils/logger";

export default function OrgRemovedPage() {
  const { initialize } = useAuthContext();
  const { enqueueSnackbar } = useSnackbar();
  const [orgName, setOrgName] = useState("");

  const { mutate: createOrg, isPending } = useMutation({
    mutationFn: async () => {
      const payload = {};
      if (orgName.trim()) {
        payload.organization_name = orgName.trim();
      }
      return axiosInstance.post(endpoints.auth.createOrganization, payload);
    },
    onSuccess: () => {
      enqueueSnackbar("Organization created successfully", {
        variant: "success",
      });
      // Re-initialize auth state so user gets fresh user data with the new org
      initialize()
        .then(() => {
          window.location.href = paths.auth.jwt.setup_org;
        })
        .catch((err) => {
          logger.error("Failed to re-initialize after org creation:", err);
          // Force reload to pick up the new org state
          window.location.href = paths.auth.jwt.setup_org;
        });
    },
    // onError shows its own toast; skip the global one so it isn't doubled.
    meta: { errorHandled: true },
    onError: (error) => {
      logger.error("Failed to create organization:", error);
      enqueueSnackbar(
        error?.message || error?.detail || "Failed to create organization",
        { variant: "error" },
      );
    },
  });

  const handleSubmit = (e) => {
    e.preventDefault();
    createOrg();
  };

  return (
    <AuthSignalLayout mode="login" stepKey="removed">
      <form
        onSubmit={handleSubmit}
        className="sg-body"
        style={{ animation: "none" }}
      >
        <Tile>{Ic.userOff(20)}</Tile>
        <Head title="You’re not part of any organization" />
        <Alert kind="info">
          Your account is still active. Create a new organization to get
          started, or contact your previous admin to be re-invited.
        </Alert>
        <Field
          label="Organization name"
          placeholder="Enter your new organization name"
          value={orgName}
          onChange={(e) => setOrgName(e.target.value)}
          help="Leave blank to auto-generate from your email domain."
        />
        <Button
          type="submit"
          busy={isPending}
          busyLabel="Creating organization"
        >
          Create new organization
        </Button>
      </form>
    </AuthSignalLayout>
  );
}
