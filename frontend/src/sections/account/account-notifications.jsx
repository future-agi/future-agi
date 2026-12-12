import React from "react";
import PropTypes from "prop-types";
import { useForm, Controller } from "react-hook-form";

import Card from "@mui/material/Card";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Grid from "@mui/material/Unstable_Grid2";
import LoadingButton from "@mui/lab/LoadingButton";
import ListItemText from "@mui/material/ListItemText";
import FormControlLabel from "@mui/material/FormControlLabel";

import FormProvider from "src/components/hook-form";
import { useSnackbar } from "src/components/snackbar";
import logger from "src/utils/logger";

// ----------------------------------------------------------------------

const NOTIFICATIONS = [
  {
    subheader: "Activity",
    caption: "Donec mi odio, faucibus at, scelerisque quis",
    items: [
      {
        id: "activity_comments",
        label: "Email me when someone comments onmy article",
      },
      {
        id: "activity_answers",
        label: "Email me when someone answers on my form",
      },
      { id: "activityFollows", label: "Email me hen someone follows me" },
    ],
  },
  {
    subheader: "Application",
    caption: "Donec mi odio, faucibus at, scelerisque quis",
    items: [
      { id: "application_news", label: "News and announcements" },
      { id: "application_product", label: "Weekly product updates" },
      { id: "application_blog", label: "Weekly blog digest" },
    ],
  },
];

// ----------------------------------------------------------------------

export default function AccountNotifications({ onSave } = {}) {
  const { enqueueSnackbar } = useSnackbar();

  const methods = useForm({
    defaultValues: {
      selected: ["activity_comments", "application_product"],
    },
  });

  const {
    watch,
    control,
    handleSubmit,
    formState: { isSubmitting },
  } = methods;

  const values = watch();

  const onSubmit = handleSubmit(async (data) => {
    if (typeof onSave !== "function") {
      enqueueSnackbar(
        "Notification preference updates are not supported in this view.",
        { variant: "warning" },
      );
      return;
    }
    try {
      await onSave(data);
      enqueueSnackbar("Notification preferences saved.", {
        variant: "success",
      });
    } catch (error) {
      logger.error("Failed to update notifications", error);
      enqueueSnackbar("Failed to update notification preferences.", {
        variant: "error",
      });
    }
  });

  const getSelected = (selectedItems, item) =>
    selectedItems.includes(item)
      ? selectedItems.filter((value) => value !== item)
      : [...selectedItems, item];

  return (
    <FormProvider methods={methods} onSubmit={onSubmit}>
      <Stack component={Card} spacing={3} sx={{ p: 3 }}>
        {NOTIFICATIONS.map((notification) => (
          <Grid key={notification.subheader} container spacing={3}>
            <Grid xs={12} md={4}>
              <ListItemText
                primary={notification.subheader}
                secondary={notification.caption}
                primaryTypographyProps={{ typography: "h6", mb: 0.5 }}
                secondaryTypographyProps={{ component: "span" }}
              />
            </Grid>

            <Grid xs={12} md={8}>
              <Stack
                spacing={1}
                sx={{ p: 3, borderRadius: 2, bgcolor: "background.neutral" }}
              >
                <Controller
                  name="selected"
                  control={control}
                  render={({ field }) => (
                    <>
                      {notification.items.map((item) => (
                        <FormControlLabel
                          key={item.id}
                          label={item.label}
                          labelPlacement="start"
                          control={
                            <Switch
                              checked={field.value.includes(item.id)}
                              onChange={() =>
                                field.onChange(
                                  getSelected(values.selected, item.id),
                                )
                              }
                            />
                          }
                          sx={{
                            m: 0,
                            width: 1,
                            justifyContent: "space-between",
                          }}
                        />
                      ))}
                    </>
                  )}
                />
              </Stack>
            </Grid>
          </Grid>
        ))}

        <LoadingButton
          type="submit"
          variant="contained"
          loading={isSubmitting}
          sx={{ ml: "auto" }}
        >
          Save Changes
        </LoadingButton>
      </Stack>
    </FormProvider>
  );
}

AccountNotifications.propTypes = {
  onSave: PropTypes.func,
};
