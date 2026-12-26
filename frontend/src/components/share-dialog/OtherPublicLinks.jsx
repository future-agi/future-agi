import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useGetSharedLinks, useUpdateSharedLink } from "src/api/shared-links";
import { useAuthContext } from "src/auth/hooks";
import { ConfirmDialog } from "src/components/custom-dialog";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { fDate } from "src/utils/format-time";
import { isLinkActive, readAccessMode, readToken } from "./shareLinkHelpers";

// The server's Admin level; effectiveLevel is the higher of the caller's
// organization and workspace levels.
const ADMIN_LEVEL = 8;

// The public links other people made to this resource. The dialog edits only
// the caller's own link, so without these its "Restricted" would read as
// private while one of them still opens the resource for anyone. The server
// lets an admin turn off anyone's link (_can_manage_link).
export default function OtherPublicLinks({ open, resourceType, resourceId }) {
  const { user, effectiveLevel } = useAuthContext();
  const canTurnOff = effectiveLevel >= ADMIN_LEVEL;
  const { data } = useGetSharedLinks(
    open ? resourceType : null,
    open ? resourceId : null,
  );
  const turnOff = useUpdateSharedLink();
  const [confirmId, setConfirmId] = useState(null);

  const links = (Array.isArray(data) ? data : []).filter(
    (link) =>
      link.created_by !== user?.id &&
      readAccessMode(link) === "public" &&
      isLinkActive(link),
  );
  if (links.length === 0) return null;

  const copy = async (link) => {
    const url = `${window.location.origin}/shared/${readToken(link)}`;
    const copied = await copyToClipboard(url);
    enqueueSnackbar(copied ? "Link copied!" : "Couldn't copy the link.", {
      variant: copied ? "success" : "warning",
    });
  };
  const confirmTurnOff = () => {
    turnOff.mutate(
      // Restricted, not revoked: people invited to the link keep it, and its
      // creator can still use the share dialog afterwards.
      { id: confirmId, access_type: "restricted" },
      {
        onSuccess: () =>
          enqueueSnackbar("Public link turned off", { variant: "success" }),
        onError: () =>
          enqueueSnackbar("Couldn't turn off the link. Please try again.", {
            variant: "error",
          }),
      },
    );
    setConfirmId(null);
  };

  return (
    <Box data-testid="other-public-links" sx={{ mb: 2 }}>
      <Typography variant="s2" component="p" color="warning.dark">
        {links.length === 1
          ? "Someone else made a public link to this. It opens without sign-in."
          : `Other people made ${links.length} public links to this. They open without sign-in.`}
        {!canTurnOff &&
          " To turn one off, ask the person who made it or a workspace admin."}
      </Typography>
      <Box sx={{ maxHeight: 120, overflowY: "auto" }}>
        {links.map((link) => (
          <Stack
            key={link.id}
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ mt: 0.5 }}
          >
            <Typography variant="s2" color="text.secondary" sx={{ flex: 1 }}>
              {`Made on ${fDate(link.created_at)}`}
            </Typography>
            {/* A trace link's address is shown once, to who made it. */}
            {readToken(link) && (
              <Button size="small" onClick={() => copy(link)}>
                Copy link
              </Button>
            )}
            {canTurnOff && (
              <Button
                size="small"
                color="error"
                disabled={Boolean(turnOff.isPending)}
                onClick={() => setConfirmId(link.id)}
              >
                Turn off
              </Button>
            )}
          </Stack>
        ))}
      </Box>
      <ConfirmDialog
        open={open && Boolean(confirmId)}
        onClose={() => setConfirmId(null)}
        title="Turn off this public link?"
        content="Only the person who made it and people invited to it by email will still be able to open it."
        action={
          <Button variant="contained" color="error" onClick={confirmTurnOff}>
            Turn off
          </Button>
        }
      />
    </Box>
  );
}

OtherPublicLinks.propTypes = {
  open: PropTypes.bool,
  resourceType: PropTypes.string,
  resourceId: PropTypes.string,
};
