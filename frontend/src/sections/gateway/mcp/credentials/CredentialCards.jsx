import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import { paths } from "src/routes/paths";

import { GatewayStatusChip } from "../../components/frame";
import StackedRowCards, {
  cardMenuAnchor,
} from "../../components/StackedRowCards";
import McpIcon from "../components/McpIcon";
import { CardSort, CardTime } from "../components/CardParts";
import { kindLabel, statusOf } from "./credentials";

const SORTS = [
  { value: "default", label: "Default order" },
  { value: "server", label: "Server A to Z" },
  { value: "newest", label: "Newest first" },
];

const createdAt = (row) => new Date(row?.created_at || 0).getTime() || 0;

function sortRows(rows, sort) {
  if (sort === "server")
    return [...rows].sort((a, b) =>
      String(a.server_id || "").localeCompare(String(b.server_id || "")),
    );
  if (sort === "newest")
    return [...rows].sort((a, b) => createdAt(b) - createdAt(a));
  return rows;
}

// The same actions the grid's last column offers, in one menu: OAuth rows
// link to the integrations page, an active key or token can be rotated, and
// an active credential revoked. Admin gating is the grid's: the items stay
// in the menu, disabled.
function CardActions({ data, context }) {
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  const oauth = data.kind === "oauth" && context.connectorsAvailable !== false;
  const rotatable =
    !oauth &&
    data.status === "active" &&
    ["bearer", "api_key"].includes(data.kind);
  const revocable = !oauth && data.status === "active";
  if (!oauth && !revocable) return null;
  const locked = !context.canEdit || context.writeHeld;
  const personal = data.scope === "user";
  return (
    <>
      <IconButton
        size="medium"
        aria-label={`Actions for ${data.server_id}`}
        aria-haspopup="menu"
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <McpIcon name="more" size={16} />
      </IconButton>
      <Menu
        anchorEl={cardMenuAnchor(anchor)}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        disableScrollLock
      >
        {oauth && (
          <MenuItem
            component="a"
            href={
              personal
                ? `${paths.dashboard.gateway.integrations}?connect=${encodeURIComponent(data.server_id)}`
                : paths.dashboard.gateway.integrations
            }
            disabled={!personal && !context.canEdit}
            onClick={close}
          >
            {personal ? "Manage your account" : "Manage shared account"}
          </MenuItem>
        )}
        {rotatable && (
          <MenuItem
            disabled={locked}
            onClick={() => {
              close();
              context.onRotate(data);
            }}
          >
            Rotate
          </MenuItem>
        )}
        {revocable && (
          <MenuItem
            disabled={locked}
            onClick={() => {
              close();
              context.onRevoke(data);
            }}
          >
            Revoke
          </MenuItem>
        )}
      </Menu>
    </>
  );
}

CardActions.propTypes = {
  data: PropTypes.object,
  context: PropTypes.object,
};

// Below 640px the credentials grid gives way to stacked cards (shell contract
// 5): the server first, the status top right, kind and dates as meta lines,
// Rotate and Revoke in a 32px menu. `context` is the grid's own (canEdit,
// writeHeld, onRotate, onRevoke); `formatDate` is the tab's date formatter.
export default function CredentialCards({ rows, context, formatDate }) {
  const [sort, setSort] = useState("default");
  const sorted = useMemo(() => sortRows(rows || [], sort), [rows, sort]);
  const when = (value) => <CardTime value={value} text={formatDate(value)} />;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <CardSort value={sort} onChange={setSort} options={SORTS} />
      <StackedRowCards
        aria-label="Credentials"
        rows={sorted}
        getId={(row) => row.id}
        renderTitle={(row) => row.server_id}
        renderMeta={(row) => [
          [kindLabel(row.kind), row.label].filter(Boolean).join(" · "),
          <span key="made">
            Created {when(row.created_at)}
            {row.rotated_at ? <> · Rotated {when(row.rotated_at)}</> : null}
          </span>,
          row.last_used_at ? (
            <span key="used">Last used {when(row.last_used_at)}</span>
          ) : row.kind === "oauth" ? (
            "Never used"
          ) : null, // The use of a token or an API key is not recorded.
        ]}
        renderStatus={(row) => {
          const status = statusOf(row.status);
          return <GatewayStatusChip tone={status.tone} label={status.label} />;
        }}
        renderAction={(row) => <CardActions data={row} context={context} />}
      />
    </Box>
  );
}

CredentialCards.propTypes = {
  rows: PropTypes.array,
  context: PropTypes.object.isRequired,
  formatDate: PropTypes.func.isRequired,
};
