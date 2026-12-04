import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import DrawerCatalog from "./DrawerCatalog";
import WorldsBrowser from "./starts/WorldsBrowser";
import { clearBuildDrafts } from "./buildDraft";
import { useReadyEnvironments } from "./readyEnvironments";
import { useCatalogAvailability } from "./useCatalogAvailability";
import { BTN_SX, T12, T14 } from "./drawerStyles";
import { SCRATCH_ITEM, worldItem } from "./starts/startItems";

/**
 * Inline Build environment catalog shown directly inside the My environments
 * tab when the workspace has no environments yet. Picking any option opens
 * that setup flow inside BuildEnvironmentDrawer (`?build=<way>`).
 */
export default function InlineBuildCatalog({ onPickWay, covered = false }) {
  const [view, setView] = useState("catalog");
  const { availableItems, availabilityNote } = useCatalogAvailability();
  const {
    worlds,
    isLoading: worldsLoading,
    error: worldsError,
    refetch: refetchWorlds,
  } = useReadyEnvironments({ enabled: view === "worlds" });

  const pick = (item) => {
    if (!item?.id) return;
    clearBuildDrafts(item.id);
    onPickWay(item.id);
  };

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        overflow: "auto",
        pt: 2.5,
        pb: 4,
      }}
    >
      <Box sx={{ maxWidth: 960 }}>
        {view === "worlds" ? (
          <>
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{ mb: 2.5 }}
            >
              <IconButton
                aria-label="Back to build environment"
                onClick={() => setView("catalog")}
                size="small"
                sx={{ color: "text.secondary", flexShrink: 0 }}
              >
                <Iconify icon="solar:alt-arrow-left-linear" width={18} />
              </IconButton>
              <Box flex={1} minWidth={0}>
                <Typography sx={{ ...T14, fontWeight: 600 }}>
                  Ready environments
                  {!worldsLoading && !worldsError && (
                    <Box
                      component="span"
                      sx={{
                        color: "text.secondary",
                        fontWeight: 500,
                        ml: 0.75,
                      }}
                    >
                      {worlds.length}
                    </Box>
                  )}
                </Typography>
                <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
                  Tables, tools, rules and scenarios, ready made. Use one with
                  your agent, or customize a copy.
                </Typography>
              </Box>
            </Stack>
            <WorldsBrowser
              worlds={worlds}
              isLoading={worldsLoading}
              error={worldsError}
              onRetry={() => refetchWorlds()}
              onOpenWorld={(w, tab) => pick(worldItem(w, tab))}
            />
          </>
        ) : (
          <>
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{ mb: 2.5 }}
            >
              <Box flex={1} minWidth={0}>
                <Typography sx={{ ...T14, fontWeight: 600 }}>
                  Build your first environment
                </Typography>
                <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
                  Choose a setup option below, or start from scratch.
                </Typography>
              </Box>
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={() => pick(SCRATCH_ITEM)}
                startIcon={
                  <Iconify icon="solar:document-add-linear" width={14} />
                }
                sx={{ ...BTN_SX, flexShrink: 0 }}
              >
                Build from scratch
              </Button>
            </Stack>
            <DrawerCatalog
              items={availableItems}
              availabilityNote={availabilityNote}
              covered={covered}
              onPick={pick}
              onBrowseWorlds={() => setView("worlds")}
            />
          </>
        )}
      </Box>
    </Box>
  );
}
InlineBuildCatalog.propTypes = {
  onPickWay: PropTypes.func.isRequired,
  covered: PropTypes.bool,
};
