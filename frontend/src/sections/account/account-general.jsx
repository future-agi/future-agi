import React from "react";
import * as Yup from "yup";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import Box from "@mui/material/Box";
import Card from "@mui/material/Card";
import Stack from "@mui/material/Stack";
import LoadingButton from "@mui/lab/LoadingButton";
import { useAuthContext } from "src/auth/hooks";

import { useSnackbar } from "src/components/snackbar";
import FormProvider, { RHFTextField } from "src/components/hook-form";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";

// ----------------------------------------------------------------------

export default function AccountGeneral() {
  const { enqueueSnackbar } = useSnackbar();

  const { user } = useAuthContext();

  const UpdateUserSchema = Yup.object().shape({
    displayName: Yup.string().trim().required("Name is required"),
    email: Yup.string(),
  });

  /** @type {Yup.InferType<typeof UpdateUserSchema>} */
  const defaultValues = {
    displayName: user?.displayName || "",
    email: user?.email || "",
  };

  const methods = useForm({
    resolver: yupResolver(UpdateUserSchema),
    defaultValues,
  });

  const {
    handleSubmit,
    formState: { isSubmitting },
  } = methods;

  const onSubmit = handleSubmit(async (data) => {
    try {
      const response = await axios.post(endpoints.stripe.updateUserFullName, {
        name: data.displayName.trim(),
      });
      if (response.status === 200) {
        enqueueSnackbar("Profile updated.", { variant: "success" });
      } else {
        enqueueSnackbar("Failed to update profile.", { variant: "error" });
      }
    } catch (error) {
      logger.error("Failed to update user", error);
      enqueueSnackbar("Failed to update profile.", { variant: "error" });
    }
  });

  return (
    <FormProvider methods={methods} onSubmit={onSubmit}>
      <Card sx={{ p: 3 }}>
        <Box
          rowGap={3}
          columnGap={2}
          display="grid"
          gridTemplateColumns={{
            xs: "repeat(1, 1fr)",
            sm: "repeat(2, 1fr)",
          }}
        >
          <RHFTextField name="displayName" label="Name" />
          <RHFTextField name="email" label="Email Address" disabled />
        </Box>

        <Stack spacing={3} alignItems="flex-end" sx={{ mt: 3 }}>
          <LoadingButton
            type="submit"
            variant="contained"
            loading={isSubmitting}
          >
            Save Changes
          </LoadingButton>
        </Stack>
      </Card>
    </FormProvider>
  );
}
