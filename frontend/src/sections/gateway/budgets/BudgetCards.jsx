import React, { useState } from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import StackedRowCards from "../components/StackedRowCards";

// One 32 px menu button next to the status pill. Org-level rows offer Edit
// and Remove; other levels are edited in Org config, so they offer that link.
function CardMenu({ row, canEdit, onEdit, onRemove, budgetEditorHref }) {
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  const isOrg = row.group === "org";
  const canEditRow = row.level === "org_limit" || row.level === "hard_limit";
  const items = [];
  if (isOrg) {
    if (canEditRow)
      items.push(
        <MenuItem
          key="edit"
          disabled={!canEdit}
          onClick={() => {
            close();
            onEdit(row);
          }}
        >
          Edit
        </MenuItem>,
      );
    if (row.removable)
      items.push(
        <MenuItem
          key="remove"
          disabled={!canEdit}
          onClick={() => {
            close();
            onRemove(row);
          }}
        >
          Remove
        </MenuItem>,
      );
  } else {
    items.push(
      <MenuItem
        key="org-config"
        component={RouterLink}
        href={budgetEditorHref}
        onClick={close}
      >
        {canEdit ? "Edit in Org config" : "View in Org config"}
      </MenuItem>,
    );
  }
  if (items.length === 0) return null;
  return (
    <>
      <IconButton
        size="medium"
        aria-label={`Actions for ${row.label}`}
        aria-haspopup="menu"
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} aria-hidden />
      </IconButton>
      <Menu anchorEl={anchor} open={Boolean(anchor)} onClose={close}>
        {items}
      </Menu>
    </>
  );
}
CardMenu.propTypes = {
  row: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  budgetEditorHref: PropTypes.string,
};

/**
 * Budget levels below 640px (shell contract section 5): one stacked card per
 * level instead of the grid. The level leads, the "at the limit" pill sits top
 * right with the 32 px row menu next to it, and the meta lines carry the
 * period, spent / limit and last saved. The caller supplies the renderers, so
 * the card shows exactly what the grid cells do.
 */
export default function BudgetCards({
  rows,
  renderTitle,
  renderMeta,
  renderStatus,
  canEdit,
  onEdit,
  onRemove,
  budgetEditorHref,
}) {
  return (
    <StackedRowCards
      aria-label="Budget levels"
      rows={rows || []}
      getId={(row) => row.id}
      renderTitle={renderTitle}
      renderMeta={renderMeta}
      renderStatus={renderStatus}
      renderAction={(row) => (
        <CardMenu
          row={row}
          canEdit={canEdit}
          onEdit={onEdit}
          onRemove={onRemove}
          budgetEditorHref={budgetEditorHref}
        />
      )}
    />
  );
}

BudgetCards.propTypes = {
  rows: PropTypes.array,
  renderTitle: PropTypes.func.isRequired,
  renderMeta: PropTypes.func.isRequired,
  renderStatus: PropTypes.func,
  canEdit: PropTypes.bool,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  budgetEditorHref: PropTypes.string,
};
