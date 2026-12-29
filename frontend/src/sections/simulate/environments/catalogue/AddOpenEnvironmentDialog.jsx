import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, useWatch } from "react-hook-form";
import { z } from "zod";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAddCatalogueOpenEnvironment } from "src/api/harness/releases";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { T12 } from "../buildDrawer/drawerStyles";
import { validateOpenEnvironmentLink } from "./catalogueParams";

const schema = z.object({
  url: z.string().transform((raw, ctx) => {
    const link = validateOpenEnvironmentLink(raw);
    if (link.ok) return link.submitUrl;
    ctx.addIssue({ code: "custom", message: link.reason });
    return z.NEVER;
  }),
});

/**
 * Dialog to add an external open environment link (OpenReward or GitHub only).
 * Validates strictly on the client before calling POST (sending raw trimmed URL
 * without WHATWG normalization) and displays 1-line errors via TextField helperText.
 */
export default function AddOpenEnvironmentDialog({ open, onClose, onAdded }) {
  const addLink = useAddCatalogueOpenEnvironment();
  const { control, handleSubmit, setError, clearErrors, reset } = useForm({
    resolver: zodResolver(schema),
    // An error stays only until the link is edited; Add link checks it again.
    reValidateMode: "onSubmit",
    defaultValues: { url: "" },
  });
  const typed = useWatch({ control, name: "url" });

  const close = () => {
    reset();
    onClose();
  };

  const submit = handleSubmit(({ url }) => {
    if (addLink.isPending) return;
    addLink.mutate(
      { url },
      {
        onSuccess: (response) => {
          onAdded?.(response.entry, response.created);
          close();
        },
        onError: (failure) =>
          setError("url", { message: errorMessage(failure) }),
      },
    );
  });

  return (
    <ModalWrapper
      open={open}
      onClose={close}
      title="Add open environment"
      subTitle="Paste an OpenReward (openreward.ai) or GitHub (github.com) environment link."
      actionBtnTitle="Add link"
      isValid={Boolean(typed.trim()) && !addLink.isPending}
      isLoading={addLink.isPending}
      onSubmit={submit}
    >
      <Box component="form" onSubmit={submit} noValidate>
        <Stack spacing={1.5}>
          <FormTextFieldV2
            control={control}
            fieldName="url"
            id="open-environment-url"
            autoFocus
            fullWidth
            size="small"
            label="Environment URL"
            placeholder="https://openreward.ai/environments/... or https://github.com/owner/repo"
            disabled={addLink.isPending}
            onChange={() => clearErrors("url")}
            InputLabelProps={{ style: { background: "none", paddingRight: 0 } }}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Added links open as Discovered · Unsupported and cannot run until an
            adapter is verified.
          </Typography>
        </Stack>
      </Box>
    </ModalWrapper>
  );
}

AddOpenEnvironmentDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onAdded: PropTypes.func,
};
