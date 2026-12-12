import PropTypes from "prop-types";
import { Box, ButtonBase, Checkbox, Stack, Typography } from "@mui/material";
import { fmtCount } from "src/sections/common/format/fmt";
import {
  isUnchangedSinceCreated,
  RowMenu,
  TimeCell,
  VersionCell,
} from "./DatasetListCells";

const stop = (e) => e.stopPropagation();

/**
 * The Datasets list on a phone: one card per dataset (name, rows, created,
 * version) in place of the table. A card opens its dataset, the checkbox
 * selects it (the selection bar acts on the selection) and the ⋮ menu is the
 * row menu; a long press or right-click opens the same menu.
 */
const DatasetCardList = ({
  items,
  selectedIds,
  onToggle,
  onOpen,
  onContextMenu,
  rowActions,
  canEdit,
  canDelete,
}) => (
  <Stack
    component="ul"
    role="list"
    aria-label="Datasets"
    gap={1}
    sx={{ listStyle: "none", m: 0, p: 0, overflowY: "auto", minHeight: 0 }}
  >
    {items.map((row) => {
      const selected = selectedIds.includes(row.id);
      return (
        <Box
          key={row.id}
          component="li"
          onClick={() => onOpen(row)}
          onContextMenu={(e) => {
            e.preventDefault();
            onContextMenu(row, e);
          }}
          sx={{
            display: "flex",
            alignItems: "flex-start",
            gap: 0.5,
            p: 1,
            border: "1px solid",
            borderColor: selected ? "primary.main" : "divider",
            borderRadius: 1,
            bgcolor: selected ? "action.selected" : "background.paper",
            cursor: "pointer",
            minWidth: 0,
          }}
        >
          <Checkbox
            size="small"
            checked={selected}
            onClick={stop}
            onChange={() => onToggle(row.id)}
            inputProps={{ "aria-label": `Select ${row.name}` }}
            sx={{ p: 0.5 }}
          />
          <Stack gap={0.5} sx={{ flex: 1, minWidth: 0 }}>
            <ButtonBase
              aria-label={`Open ${row.name}`}
              onClick={(e) => {
                e.stopPropagation();
                onOpen(row);
              }}
              sx={{ justifyContent: "flex-start", textAlign: "left" }}
            >
              <Typography
                typography="s1"
                fontWeight="fontWeightSemiBold"
                color="text.primary"
                sx={{ overflowWrap: "anywhere" }}
              >
                {row.name}
              </Typography>
            </ButtonBase>
            <Stack
              direction="row"
              alignItems="center"
              flexWrap="wrap"
              columnGap={1.5}
              rowGap={0.25}
            >
              <Typography typography="s2" color="text.secondary">
                {fmtCount(Number(row.numberOfDatapoints) || 0, "row")}
              </Typography>
              <Stack
                direction="row"
                alignItems="center"
                gap={0.5}
                // A tap on the time shows the exact time; it does not open the
                // dataset.
                onClick={stop}
              >
                <Typography typography="s2" color="text.secondary">
                  Created
                </Typography>
                <TimeCell
                  value={row.createdAt ?? row.created_at}
                  by={row.created_by_name}
                  tapForTime
                />
              </Stack>
              {!isUnchangedSinceCreated(
                row.updated_at,
                row.createdAt ?? row.created_at,
              ) &&
                row.updated_at && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    gap={0.5}
                    onClick={stop}
                  >
                    <Typography typography="s2" color="text.secondary">
                      Updated
                    </Typography>
                    <TimeCell
                      value={row.updated_at}
                      by={row.latest_version?.created_by_name}
                      tapForTime
                      testId="dataset-card-updated"
                    />
                  </Stack>
                )}
              {row.latest_version && <VersionCell row={row} />}
            </Stack>
          </Stack>
          <Box onClick={stop} sx={{ flexShrink: 0 }}>
            <RowMenu
              row={row}
              actions={rowActions}
              canEdit={canEdit}
              canDelete={canDelete}
            />
          </Box>
        </Box>
      );
    })}
  </Stack>
);

DatasetCardList.propTypes = {
  items: PropTypes.array.isRequired,
  selectedIds: PropTypes.array.isRequired,
  onToggle: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  onContextMenu: PropTypes.func.isRequired,
  rowActions: PropTypes.object,
  canEdit: PropTypes.bool,
  canDelete: PropTypes.bool,
};

export default DatasetCardList;
