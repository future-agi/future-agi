import PropTypes from "prop-types";
import { Box } from "@mui/material";

/**
 * Presentational stacked cards used instead of a table below 640px
 * (shell contract section 5). Primary field first (14/500), meta lines 12px
 * muted, status pill top right with the row action next to it.
 */
export default function StackedRowCards({
  rows,
  getId,
  renderTitle,
  renderMeta,
  renderStatus,
  renderAction,
  onOpen,
  "aria-label": ariaLabel,
}) {
  return (
    <Box
      component="ul"
      role="list"
      aria-label={ariaLabel}
      data-testid="stacked-row-cards"
      sx={{
        listStyle: "none",
        m: 0,
        p: 0,
        display: "flex",
        flexDirection: "column",
        gap: "8px",
        width: "100%",
        minWidth: 0,
        overflowX: "hidden",
      }}
    >
      {(rows || []).map((row, index) => {
        const id = getId ? getId(row, index) : index;
        const open = () => onOpen && onOpen(row);
        const meta = renderMeta ? renderMeta(row) : null;
        const metaLines = Array.isArray(meta) ? meta.filter(Boolean) : meta;
        return (
          <Box
            component="li"
            key={id}
            data-testid="stacked-row-card"
            onClick={open}
            sx={{
              display: "flex",
              alignItems: "flex-start",
              gap: "8px",
              p: "12px",
              border: "1px solid #e4e4e7",
              borderRadius: "8px",
              bgcolor: "background.paper",
              cursor: onOpen ? "pointer" : "default",
              minWidth: 0,
              "&:hover": onOpen ? { bgcolor: "action.hover" } : undefined,
            }}
          >
            <Box
              role={onOpen ? "button" : undefined}
              tabIndex={onOpen ? 0 : undefined}
              onKeyDown={(e) => {
                if (!onOpen) return;
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  open();
                }
              }}
              sx={{
                flex: 1,
                minWidth: 0,
                display: "flex",
                flexDirection: "column",
                gap: "2px",
                borderRadius: "6px",
                "&:focus-visible": {
                  outline: "2px solid #7857fc",
                  outlineOffset: 2,
                },
              }}
            >
              <Box
                sx={{
                  fontSize: 14,
                  fontWeight: 500,
                  lineHeight: "20px",
                  overflowWrap: "anywhere",
                }}
              >
                {renderTitle(row)}
              </Box>
              {Array.isArray(metaLines)
                ? metaLines.map((line, i) => (
                    <Box
                      key={i}
                      sx={{
                        fontSize: 12,
                        lineHeight: "16px",
                        color: "text.secondary",
                        overflowWrap: "anywhere",
                      }}
                    >
                      {line}
                    </Box>
                  ))
                : metaLines && (
                    <Box
                      sx={{
                        fontSize: 12,
                        lineHeight: "16px",
                        color: "text.secondary",
                      }}
                    >
                      {metaLines}
                    </Box>
                  )}
            </Box>
            <Box
              onClick={(e) => e.stopPropagation()}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: "4px",
                flexShrink: 0,
              }}
            >
              {renderStatus ? renderStatus(row) : null}
              {renderAction ? (
                <Box
                  sx={{
                    width: 32,
                    height: 32,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                  }}
                >
                  {renderAction(row)}
                </Box>
              ) : null}
            </Box>
          </Box>
        );
      })}
    </Box>
  );
}

StackedRowCards.propTypes = {
  rows: PropTypes.array,
  getId: PropTypes.func,
  renderTitle: PropTypes.func.isRequired,
  renderMeta: PropTypes.func,
  renderStatus: PropTypes.func,
  renderAction: PropTypes.func,
  onOpen: PropTypes.func,
  "aria-label": PropTypes.string,
};

// Row menus open below the whole card (right edges aligned) so the popover
// never covers the card's own lines. Outside a card (grid rows) the trigger
// itself stays the anchor.
export function cardMenuAnchor(trigger) {
  return trigger?.closest?.('[data-testid="stacked-row-card"]') || trigger;
}
