import { Button, Typography, useTheme } from "@mui/material";
import Box from "@mui/material/Box/Box";
import PropTypes from "prop-types";
import React, { useMemo } from "react";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import { countedSteps, listedSteps, menuesConstant } from "./../constant";
import { useInviteAccess } from "../useInviteAccess";
import { statusColors } from "src/utils/runStatus";

// Each setup step's state, as a role in the one status map.
const STEP_ROLE = {
  complete: "success",
  active: "info",
  incomplete: "neutral",
};

const stepColors = (theme, status) => {
  const role = STEP_ROLE[status] || "neutral";
  if (role === "neutral") {
    return {
      iconColor: theme.palette.text.primary,
      titleColor: theme.palette.text.primary,
      iconBackgroundColor: theme.palette.background.neutral,
      hoverIconBackgroundColor: theme.palette.background.neutral,
      borderColor: theme.palette.divider,
      hoverColor: "",
      backgroundColor: "",
    };
  }
  const c = statusColors(theme, role);
  return {
    iconColor: c.fg,
    titleColor: theme.palette.text.primary,
    iconBackgroundColor: c.bg,
    hoverIconBackgroundColor: c.bg,
    borderColor: c.solid,
    hoverColor: role === "success" ? c.bg : "",
    backgroundColor: "",
  };
};

const InitialSetup = ({ currentLabel, setCurrentLabel, data }) => {
  const theme = useTheme();
  const { menusList, keySelector } = menuesConstant;
  const { countsInvite } = useInviteAccess();

  const menus = useMemo(() => {
    const menu = JSON.parse(JSON.stringify(menusList));
    return [...menu].map((item) => {
      if (item.label === currentLabel) {
        item.status = "active";
      } else if (data?.[keySelector[item.label]]) {
        item.status = "complete";
      } else {
        item.status = "incomplete";
      }
      return item;
    });
  }, [currentLabel, data, keySelector, menusList]);

  // Every step is listed; the count is over the steps that count for this
  // reader.
  const shownMenus = listedSteps(menus);
  const counted = countedSteps(shownMenus, countsInvite);
  // A step counts as done from its check, not its status: the open step's
  // status is "active" even when its check is done.
  const isDone = (item) => Boolean(data?.[keySelector[item.label]]);
  const doneCount = counted.filter(isDone).length;

  const handleMenuClick = (selected) => {
    setCurrentLabel(selected.label);
  };

  return (
    <Box p={"16px"}>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: "2px",
          minWidth: { xs: 0, md: "270px" },
          maxWidth: { xs: "100%", md: "270px" },
        }}
      >
        <Typography
          variant="s1"
          fontWeight={"fontWeightSemiBold"}
          color={"text.primary"}
        >
          Setup steps
        </Typography>
        <Typography
          variant="s2"
          fontWeight={"fontWeightRegular"}
          color="text.secondary"
        >
          {`${doneCount} of ${counted.length} done`}
        </Typography>
      </Box>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          gap: "8px",
          marginTop: "16px",
          // minWidth: "max-content",
          // maxWidth: "max-content",
        }}
      >
        {shownMenus.map((item) => {
          const color = stepColors(theme, item.status || "incomplete");
          return (
            <Button
              key={item.label}
              fullWidth
              size="large"
              sx={{
                display: "flex",
                flexDirection: "row",
                justifyContent: "flex-start",
                alignItems: "center",
                px: "4px",
                border: "1px solid",
                borderColor: color.borderColor,
                bgcolor: color.backgroundColor,
                "& .MuiButton-startIcon": {
                  mr: "10px",
                  ml: 0,
                  display: "flex",
                  alignItems: "center",
                },
                "&:hover": {
                  bgcolor: color.hoverColor || "action.hover",
                },
              }}
              onClick={() => handleMenuClick(item)}
              startIcon={
                <Box
                  data-testid={`setup-step-icon-${item.label}`}
                  sx={{
                    bgcolor: color.iconBackgroundColor,
                    color: color.iconColor,
                    height: "28px",
                    width: "28px",
                    borderRadius: "4px",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    flexShrink: 0,
                  }}
                >
                  {item.status === "complete" ? (
                    <Iconify
                      icon="solar:check-linear"
                      width={14}
                      aria-hidden
                      data-testid={`setup-step-complete-icon-${item.label}`}
                    />
                  ) : (
                    <SvgColor
                      width={14}
                      src={item.icon}
                      aria-hidden
                      sx={{
                        color: color.iconColor,
                      }}
                    />
                  )}
                </Box>
              }
            >
              <Typography
                variant="s2"
                fontWeight={
                  item.status === "active"
                    ? "fontWeightSemiBold"
                    : "fontWeightRegular"
                }
                color={"text.primary"}
                sx={{
                  textAlign: "left",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                }}
              >
                {item.title}
              </Typography>
              {isDone(item) && (
                <>
                  {" "}
                  <Typography
                    component="span"
                    variant="body_sm"
                    color="text.secondary"
                    sx={{ ml: "auto", pl: "8px", flexShrink: 0 }}
                  >
                    Done
                  </Typography>
                </>
              )}
            </Button>
          );
        })}
      </Box>
    </Box>
  );
};

export default InitialSetup;

InitialSetup.propTypes = {
  setCurrentLabel: PropTypes.func,
  currentLabel: PropTypes.string,
  setShowDemoModal: PropTypes.func,
  data: PropTypes.object,
};
