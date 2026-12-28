import React, { useEffect } from "react";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";

import { usePathname } from "src/routes/hooks";
import { useAuthContext } from "src/auth/hooks";

import { hideScroll } from "src/theme/css";

import { NavSectionMini } from "src/components/nav-section";

import { NAV } from "../config-layout";
import {
  useNavDashBoardData,
  useNavGatewayData,
  useNavSettingsData,
  useNavUpgradeData,
  useWorkspaceSettingsNav,
} from "./config-navigation";
import { IconButton, Tooltip, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";
import ProductSwitcher from "src/sections/omega/shell/ProductSwitcher";
import { isGatewayPath } from "src/sections/omega/shell/products";
import GatewayRail from "src/sections/gateway/shell/GatewayRail";
import { useSettingsContext } from "src/components/settings";
import WorkspaceSwitcher from "./WorkspaceSwitcher/WorkspaceSwitcher";
import { useSettingsOpen, syncSettingsOpen } from "./states";
import { useNavigate } from "react-router";
import RunningNow from "./RunningNow";
import { useShellNavData } from "./useShellNavData";
import SearchCommandsButton from "src/sections/common/CommandPalette/SearchCommandsButton";

// ----------------------------------------------------------------------

const PANEL_LIST_SX = {
  flex: 1,
  minHeight: 0,
  overflowX: "hidden",
  ...hideScroll.y,
};

export default function NavMini() {
  const { user } = useAuthContext();
  const settings = useSettingsContext();
  const navData = useShellNavData();
  const navUpgradeData = useNavUpgradeData();

  const navDashboardData = useNavDashBoardData();

  const navSettingsData = useNavSettingsData();
  const navGatewayData = useNavGatewayData();
  const { settingOpen, setSettingOpen } = useSettingsOpen();
  const navigate = useNavigate();
  const pathname = usePathname();
  const onGateway = isGatewayPath(pathname);

  // Detect workspace-specific settings route
  const wsMatch = pathname.match(
    /\/dashboard\/settings\/workspace\/([0-9a-f-]{36})/,
  );
  const activeWorkspaceId = wsMatch ? wsMatch[1] : null;
  const workspaceNav = useWorkspaceSettingsNav(activeWorkspaceId);

  // Keep the gateway rail; elsewhere the settings panel follows the URL both ways.
  useEffect(() => {
    if (isGatewayPath(pathname)) {
      setSettingOpen(false);
    } else {
      syncSettingsOpen(pathname, setSettingOpen);
    }
  }, [pathname, setSettingOpen]);

  return (
    <Box
      sx={{
        flexShrink: { xs: 0 },
        width: { xs: NAV.W_MINI },
        backgroundColor: "background.default",
        borderRight: (theme) => `1px solid ${theme.palette.divider}`,
        paddingBottom: "16px",
        position: "relative", // important for settings panel overlay
        height: "100vh",
        overflow: "hidden",
      }}
    >
      <Stack
        sx={{
          // pb: 2,
          height: 1,
          // position: "fixed",
          width: NAV.W_MINI,

          ...hideScroll.x,
        }}
        direction={"column"}
        alignItems={"center"}
        height={"100%"}
      >
        {/* Design system: same rhythm as the open sidebar — 8px top,
            4px between header rows, 24px rows, a hairline in place of each
            group label, and the bottom block under a subtle top border. */}
        <Stack sx={{ pt: "8px", width: 1 }} gap="4px" alignItems="center">
          <ProductSwitcher collapsed />
          <Tooltip title="Expand sidebar" placement="right">
            <IconButton
              aria-label="Expand sidebar"
              onClick={() =>
                settings.onUpdate(
                  "themeLayout",
                  settings.themeLayout === "vertical" ? "mini" : "vertical",
                )
              }
              size="small"
              sx={{
                color: "text.secondary",
                width: 36,
                p: 0,
                "&:hover": { bgcolor: "action.hover" },
              }}
            >
              <SvgColor
                sx={{ height: "16px", width: "16px" }}
                src="/assets/icons/navbar/ic_nav_expand.svg"
              />
            </IconButton>
          </Tooltip>
          <WorkspaceSwitcher collapsed />
          <Box sx={{ pt: "12px" }}>
            <SearchCommandsButton collapsed />
          </Box>
          {!onGateway && (
            <NavSectionMini
              data={navDashboardData}
              slotProps={{
                currentRole: user?.role,
                gap: 0,
              }}
            />
          )}
        </Stack>

        {onGateway ? (
          <GatewayRail groups={navGatewayData} collapsed />
        ) : (
          <NavSectionMini
            data={navData}
            slotProps={{
              currentRole: user?.role,
              gap: 0,
            }}
          />
        )}
        <Box sx={{ flexGrow: 1 }} />

        <Stack
          alignItems="center"
          sx={{
            width: 1,
            mt: 1,
            pt: 1,
            pb: 1,
            borderTop: (theme) => `1px solid ${theme.palette.border.subtle}`,
          }}
        >
          {!onGateway && <RunningNow collapsed />}
          <NavSectionMini
            data={navUpgradeData}
            slotProps={{
              currentRole: user?.role,
              gap: 0,
            }}
          />
        </Stack>
      </Stack>

      <Box
        sx={{
          position: "absolute",
          top: 0,
          width: NAV.W_VERTICAL - 194,
          left: 6,
          height: "100%",
          display: "flex",
          flexDirection: "column",
          bgcolor: "background.default",
          transform: settingOpen ? "translateX(0)" : "translateX(100%)",
          transition: (theme) =>
            theme.transitions.create("transform", {
              duration: theme.transitions.duration.shorter,
              easing: theme.transitions.easing.easeInOut,
            }),
          zIndex: 1200,
        }}
      >
        {workspaceNav ? (
          <>
            <Box sx={{ padding: 1 }}>
              <Box
                sx={{
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  display: "flex",
                  alignItems: "center",
                  paddingBottom: 1,
                }}
              >
                <IconButton
                  size="small"
                  onClick={() =>
                    navigate("/dashboard/settings/profile-settings")
                  }
                  sx={{
                    p: 0,
                    width: 20,
                    minWidth: "auto",
                  }}
                >
                  <SvgColor
                    src="/assets/icons/custom/lucide--chevron-right.svg"
                    sx={{ transform: "rotate(180deg)" }}
                    width={14}
                    height={14}
                    color="text.secondary"
                  />
                </IconButton>
              </Box>
              <Typography
                variant="caption"
                fontWeight={600}
                sx={{ mt: 1, px: 1, display: "block" }}
                noWrap
              >
                {workspaceNav.name}
              </Typography>
            </Box>
            <Box sx={PANEL_LIST_SX}>
              <NavSectionMini
                data={workspaceNav.data}
                slotProps={{
                  currentRole: user?.role,
                  gap: 0,
                }}
                sx={{ paddingTop: 1 }}
              />
            </Box>
          </>
        ) : (
          <>
            <Box sx={{ padding: 1 }}>
              <Box
                sx={{
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  display: "flex",
                  alignItems: "center",
                  paddingBottom: 1,
                }}
              >
                <IconButton
                  size="small"
                  onClick={() => {
                    const appRedirectUrl = localStorage.getItem(
                      "redirect-url-from-settings",
                    );
                    navigate(appRedirectUrl || "/dashboard/develop");
                    setSettingOpen(false);
                    localStorage.removeItem("redirect-url-from-settings");
                  }}
                  sx={{
                    p: 0,
                    width: 20,
                    minWidth: "auto",
                  }}
                >
                  <SvgColor
                    src="/assets/icons/custom/lucide--chevron-right.svg"
                    sx={{ transform: "rotate(180deg)" }}
                    width={14}
                    height={14}
                    color="text.primary"
                  />
                </IconButton>
              </Box>
            </Box>
            <Box sx={PANEL_LIST_SX}>
              <NavSectionMini
                data={navSettingsData}
                slotProps={{
                  currentRole: user?.role,
                  gap: 0,
                }}
                sx={{ paddingTop: 1.5 }}
              />
            </Box>
          </>
        )}
      </Box>
    </Box>
  );
}
