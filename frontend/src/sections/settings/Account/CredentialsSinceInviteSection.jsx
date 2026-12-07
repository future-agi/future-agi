import React, { useState } from "react";
import {
  Button,
  IconButton,
  ListItemIcon,
  Menu,
  MenuItem,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { ConfirmDialog } from "src/components/custom-dialog";
import { fDateTime } from "src/utils/format-time";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

export const CREDENTIALS_SINCE_INVITE_QUERY_KEY = ["credentials-since-invite"];

// API keys and MCP access tokens from the older connection flow that the
// account added after its password was first set from an invitation link.
// Shown once the address's owner has reset the password, with Revoke for each
// and Revoke all; nothing is turned off unless they choose to. Connections
// made from MCP apps are not listed or revoked here.
const CredentialsSinceInviteSection = () => {
  const queryClient = useQueryClient();
  const [menu, setMenu] = useState(null);
  const [confirming, setConfirming] = useState(null);

  const { data } = useQuery({
    queryKey: CREDENTIALS_SINCE_INVITE_QUERY_KEY,
    queryFn: async () => {
      const response = await axios.get(endpoints.credentialsSinceInvite.list());
      return response.data;
    },
    // An offer: on any failure (including a refused SAML session) the
    // section stays hidden instead of showing an error.
    retry: false,
    meta: { errorHandled: true },
  });

  const onRevoked = (message) => {
    enqueueSnackbar(message, { variant: "success" });
    setConfirming(null);
    queryClient.invalidateQueries({
      queryKey: CREDENTIALS_SINCE_INVITE_QUERY_KEY,
    });
  };
  const onFailed = () => {
    enqueueSnackbar("Couldn't revoke. Try again.", { variant: "error" });
  };

  const { mutate: revokeOne, isPending: isRevokingOne } = useMutation({
    mutationFn: (item) =>
      axios.post(endpoints.credentialsSinceInvite.revoke(), {
        kind: item.kind,
        id: item.id,
      }),
    onSuccess: (_, item) => onRevoked(`${item.name} revoked`),
    onError: onFailed,
    meta: { errorHandled: true },
  });

  const { mutate: revokeAll, isPending: isRevokingAll } = useMutation({
    mutationFn: () =>
      axios.post(endpoints.credentialsSinceInvite.revokeAll(), {}),
    onSuccess: () => onRevoked("All revoked"),
    onError: onFailed,
    meta: { errorHandled: true },
  });

  const items = data?.items ?? [];
  const mailboxConfirmed = data?.mailbox_confirmed ?? data?.mailboxConfirmed;
  if (!mailboxConfirmed || items.length === 0) {
    return null;
  }

  const since = fDateTime(data?.since);
  const isPending = isRevokingOne || isRevokingAll;

  const handleConfirm = () => {
    if (confirming === "all") {
      revokeAll();
    } else if (confirming) {
      revokeOne(confirming);
    }
  };

  return (
    <Section
      title="Review access added to your account"
      description={`Your password was first set from an invitation link on ${since}. These were added since. Revoke any you don't recognise. Connections made from MCP apps aren't listed here and aren't revoked by this.`}
      actions={
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => setConfirming("all")}
        >
          Revoke all
        </Button>
      }
      sx={{ width: "670px", mt: 2 }}
    >
      <Table size="small">
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            <TableCell>Name</TableCell>
            <TableCell>Type</TableCell>
            <TableCell>Added</TableCell>
            <TableCell align="right" />
          </TableRow>
        </TableHead>
        <TableBody>
          {items.map((item) => (
            <TableRow
              key={`${item.kind}-${item.id}`}
              hover
              sx={{ height: ROW_HEIGHT.default }}
            >
              <TableCell>
                <Typography variant="s1" color="text.primary">
                  {item.name}
                </Typography>
              </TableCell>
              <TableCell>
                <Typography variant="s1" color="text.secondary">
                  {item.label}
                </Typography>
              </TableCell>
              <TableCell>
                <Typography variant="s1" color="text.secondary">
                  {fDateTime(item.created_at ?? item.createdAt)}
                </Typography>
              </TableCell>
              <TableCell align="right">
                <IconButton
                  size="small"
                  aria-label={`Actions for ${item.name}`}
                  onClick={(event) =>
                    setMenu({ anchor: event.currentTarget, item })
                  }
                >
                  <Iconify icon="solar:menu-dots-bold" />
                </IconButton>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>

      <Menu
        anchorEl={menu?.anchor}
        open={Boolean(menu)}
        onClose={() => setMenu(null)}
      >
        <MenuItem
          onClick={() => {
            setConfirming(menu.item);
            setMenu(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:forbidden-circle-linear" width={16} />
          </ListItemIcon>
          Revoke
        </MenuItem>
      </Menu>

      <ConfirmDialog
        open={Boolean(confirming)}
        onClose={() => setConfirming(null)}
        closeDisabled={isPending}
        title={confirming === "all" ? "Revoke all?" : "Revoke this?"}
        content={
          confirming === "all"
            ? "Every API key and MCP access token listed here stops working."
            : `${confirming?.name ?? ""} stops working.`
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={isPending}
            onClick={handleConfirm}
          >
            Revoke
          </LoadingButton>
        }
      />
    </Section>
  );
};

export default CredentialsSinceInviteSection;
