// Share › Public link (W4-6; W4-SCOPE §6 A3): a public, read-only link to a
// dataset on the platform's one share-link system (/tracer/shared-links/),
// behind the workspace sharing policy. Admins create and turn links off;
// others see whether links are on. Renders nothing until the policy loads.
// While the policy is off no link opens; an admin still sees the dataset's
// active link, marked as not opening, with Turn off.
import {
  Box,
  Button,
  Checkbox,
  Collapse,
  Divider,
  FormControlLabel,
  Link,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import PropTypes from "prop-types";
import React, { useState } from "react";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import useDataGridLayout from "src/sections/develop-detail/DataTab/DataGrid/useDataGridLayout";
import StatusLine from "src/sections/common/Access/StatusLine";
import useStatusLine from "src/sections/common/Access/useStatusLine";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useSharingPolicyQuery } from "src/api/develop/dataset-access";
import {
  useCreateSharedLink,
  useDeleteSharedLink,
  useGetSharedLinks,
  useReissueSharedLink,
} from "src/api/shared-links";
import CopyButton from "src/sections/common/ux/CopyButton";
import { replayBlockProps } from "src/utils/replay-block";
import {
  anyoneLine,
  defaultExpiry,
  earlierLine,
  expiryChoices,
  expiryLabel,
  isActive,
  isReissuableLegacy,
  pausedLine,
  publicUrl,
  publishableColumns,
  viewsLine,
} from "./publicLinkModel";

const errorText = (e, fallback) =>
  e?.error || e?.result || e?.message || fallback;

function CreateForm({ datasetId, policy, onDone, say }) {
  const create = useCreateSharedLink();
  const [days, setDays] = useState(defaultExpiry(policy));
  const choices = expiryChoices(policy);
  // The grid's own read, from its cache when the table is already open.
  const {
    data: table,
    isPending,
    isError,
  } = useQuery(getDatasetQueryOptions(datasetId, 0, [], [], ""));
  const layout = useDataGridLayout(datasetId, { commands: false });
  const columns = publishableColumns(
    layout.columns,
    table?.data?.result?.column_config,
  );
  // Starts at the columns this person sees in the table: what they hid there
  // is stored in their view only, so the server cannot know it.
  const [picked, setPicked] = useState(null);
  const chosen = picked ?? columns.filter((c) => !c.hidden).map((c) => c.id);
  const submit = () =>
    create.mutate(
      {
        resource_type: "dataset",
        resource_id: datasetId,
        access_type: "public",
        expires_in_days: days,
        column_ids: chosen,
        version: "latest",
      },
      {
        onSuccess: () => {
          say("Public link created");
          onDone();
        },
        onError: (e) => say(errorText(e, "Couldn't create the link."), "error"),
      },
    );
  return (
    <Box
      data-testid="public-link-form"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      {/* What dataset_public_link.read_page serves, and nothing else. */}
      <Typography variant="s2" data-testid="public-link-shows">
        Anyone with the link can read these columns, with the rows as they are
        when they open it. Archived rows, experiments and human labels are left
        out, and so is a column you add later. A failed cell shows as empty,
        without its error.
      </Typography>
      <Box
        role="group"
        aria-label="Columns the link shows"
        sx={{ maxHeight: 160, overflowY: "auto" }}
      >
        {columns.map((c) => (
          <FormControlLabel
            key={c.id}
            control={
              <Checkbox
                size="small"
                checked={chosen.includes(c.id)}
                onChange={(e) =>
                  setPicked(
                    e.target.checked
                      ? [...chosen, c.id]
                      : chosen.filter((id) => id !== c.id),
                  )
                }
              />
            }
            label={<Typography variant="s2">{c.label}</Typography>}
          />
        ))}
        {columns.length === 0 && (
          <Typography variant="s2" color="text.secondary">
            {isPending
              ? "Loading the columns…"
              : isError
                ? "The columns couldn't be loaded. Close this and try again."
                : "This dataset has no column to show."}
          </Typography>
        )}
      </Box>
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography variant="s2">Expires in</Typography>
        <Select
          size="small"
          value={days ?? ""}
          onChange={(e) => setDays(e.target.value)}
          inputProps={{ "aria-label": "Link expires in" }}
          sx={{ typography: "s2", "& .MuiSelect-select": { py: 0.5 } }}
        >
          {choices.map((d) => (
            <MenuItem key={d} value={d} sx={{ typography: "s2" }}>
              {expiryLabel(d)}
            </MenuItem>
          ))}
        </Select>
        <Box sx={{ flex: 1 }} />
        <Button size="small" onClick={onDone}>
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          onClick={submit}
          disabled={create.isPending || !days || chosen.length === 0}
        >
          Create
        </Button>
      </Stack>
    </Box>
  );
}
CreateForm.propTypes = {
  datasetId: PropTypes.string.isRequired,
  policy: PropTypes.object.isRequired,
  say: PropTypes.func.isRequired,
  onDone: PropTypes.func.isRequired,
};

export default function PublicLinkSection({ datasetId }) {
  const { currentWorkspaceId } = useWorkspace() ?? {};
  const { data: policy } = useSharingPolicyQuery(currentWorkspaceId);
  // Only admins make and turn off links, so only they read them (also
  // while the policy is off: a link made before still needs Turn off).
  const { data: links = [] } = useGetSharedLinks(
    policy?.can_edit ? "dataset" : null,
    datasetId,
  );
  const revoke = useDeleteSharedLink();
  const reissue = useReissueSharedLink();
  const [creating, setCreating] = useState(false);
  const [showEarlier, setShowEarlier] = useState(false);
  const [status, say] = useStatusLine();
  if (!policy) return null;
  const admin = Boolean(policy.can_edit);
  if (!policy.public_links && !admin) return null;

  const wrap = (children) => (
    <Box data-testid="public-link-section">
      <Divider sx={{ my: 1 }} />
      <Typography
        variant="s1"
        fontWeight="fontWeightSemiBold"
        sx={{ display: "block", mb: 0.75 }}
      >
        Public link
      </Typography>
      {children}
    </Box>
  );

  if (!admin)
    return wrap(
      <Typography variant="s2" color="text.secondary">
        Public links are on for this workspace; an admin creates them.
      </Typography>,
    );

  const off = !policy.public_links;
  const active = links.find((l) => isActive(l));
  const reissuableLegacy = links.filter((l) => isReissuableLegacy(l));
  const earlier = links.filter((l) => !isActive(l) && !isReissuableLegacy(l));
  const url = active ? publicUrl(window.location.origin, active) : null;
  return wrap(
    <Stack spacing={1}>
      {off && (
        <Typography
          variant="s2"
          color="text.secondary"
          data-testid="public-link-policy-off"
        >
          {`Public links are off for ${policy.workspace_name}. Turn them on in `}
          <Link
            href={`/dashboard/settings/workspace/${policy.workspace_id}/general`}
            underline="always"
          >
            Workspace settings › General
          </Link>
        </Typography>
      )}
      {active ? (
        <>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            {/* The link opens without sign-in: replay keeps only an empty box. */}
            <TextField
              {...replayBlockProps()}
              size="small"
              value={url}
              fullWidth
              InputProps={{
                readOnly: true,
                sx: { typography: "s2", fontFamily: "monospace" },
              }}
              inputProps={{ "aria-label": "Public link" }}
              onFocus={(e) => e.target.select()}
            />
            <CopyButton value={url} tooltip="Copy public link" />
          </Box>
          <Typography
            variant="s2"
            color={off ? "warning.dark" : "text.secondary"}
            data-testid="public-link-line"
          >
            {off
              ? pausedLine(active, policy.workspace_name)
              : anyoneLine(active)}
          </Typography>
          {active.column_names?.length > 0 && (
            <Typography
              variant="s2"
              color="text.secondary"
              data-testid="public-link-columns"
            >
              {`Columns: ${active.column_names.join(", ")}`}
            </Typography>
          )}
          <Stack direction="row" alignItems="center">
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{ flex: 1 }}
              data-testid="public-link-views"
            >
              {viewsLine(active)}
            </Typography>
            <Button
              size="small"
              color="error"
              disabled={revoke.isPending}
              onClick={() =>
                revoke.mutate(active.id, {
                  onSuccess: () => say("Public link turned off"),
                  onError: (e) =>
                    say(errorText(e, "Couldn't turn the link off."), "error"),
                })
              }
            >
              Turn off
            </Button>
          </Stack>
        </>
      ) : off ? null : creating ? (
        <CreateForm
          datasetId={datasetId}
          policy={policy}
          onDone={() => setCreating(false)}
          say={say}
        />
      ) : (
        <Box>
          <Button
            size="small"
            variant="outlined"
            onClick={() => setCreating(true)}
          >
            Create public link
          </Button>
        </Box>
      )}
      {reissuableLegacy.length > 0 && (
        <Stack spacing={0.75} data-testid="public-link-legacy-list">
          {reissuableLegacy.map((l) => (
            <Stack
              key={l.id}
              direction="row"
              alignItems="center"
              spacing={1}
              data-testid={`legacy-link-row-${l.id}`}
            >
              <Typography variant="s3" color="text.secondary" sx={{ flex: 1 }}>
                Legacy link from before dataset versioning — no longer opens.
                Reissue to create a versioned public link.
              </Typography>
              {!off && (
                <Button
                  size="small"
                  variant="outlined"
                  disabled={reissue.isPending}
                  onClick={() =>
                    reissue.mutate(l.id, {
                      onSuccess: () => say("Public link reissued"),
                      onError: (e) =>
                        say(
                          errorText(e, "Couldn't reissue the link."),
                          "error",
                        ),
                    })
                  }
                >
                  Reissue
                </Button>
              )}
            </Stack>
          ))}
        </Stack>
      )}
      {earlier.length > 0 && (
        <Box>
          <Button
            size="small"
            variant="text"
            onClick={() => setShowEarlier((v) => !v)}
            sx={{ px: 0.5 }}
          >
            {`Earlier links (${earlier.length})`}
          </Button>
          <Collapse in={showEarlier}>
            <Stack spacing={0.5} sx={{ pl: 1 }}>
              {earlier.map((l) => (
                <Typography key={l.id} variant="s3" color="text.secondary">
                  {earlierLine(l)}
                </Typography>
              ))}
            </Stack>
          </Collapse>
        </Box>
      )}
      <StatusLine status={status} testId="public-link-status" />
    </Stack>,
  );
}

PublicLinkSection.propTypes = { datasetId: PropTypes.string };
