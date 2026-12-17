import ExternalContentFrame from "src/components/external-content/ExternalContentFrame";
import { LIST_EMPTY_PT_NO_TABS } from "src/sections/common/ux/listPageLayout";
import {
  Box,
  Button,
  DialogContent,
  DialogTitle,
  Link,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useState } from "react";
import Iconify from "src/components/iconify";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { useAuthContext } from "src/auth/hooks";
import { LIST_ITEMS } from "./common";
import { trackEvent, Events, PropertyName } from "src/utils/Mixpanel";
import { useNavigate } from "react-router-dom";

const VIDEO_URL = "https://www.loom.com/embed/f13e7911fb5c4ec583c72dc20acbc83a";
const VIDEO_TITLE = "How to create scenarios";

// The shared empty pattern (as the Agents list): an icon tile, one title, one
// sentence, one Add scenario, the numbered steps and a quiet link that opens
// the how-to video only when asked for. The one docs entry is the page
// header's View docs.
// `underHeader`: the page already shows its own title above, so the screen
// drops its top padding (and, with no tab row, adds back the tab row's height).
const SimulationScenarioEmptyScreen = ({ underHeader = false }) => {
  const [videoOpen, setVideoOpen] = useState(false);
  const { role } = useAuthContext();
  const navigate = useNavigate();

  const handleAddScenario = () => {
    trackEvent(Events.scenarioAddClicked, {
      [PropertyName.click]: true,
    });
    navigate("/dashboard/simulate/scenarios/create");
  };

  return (
    <>
      <EmptyLayout
        icon="/assets/icons/navbar/ic_sessions.svg"
        title="No scenarios yet"
        description={
          "Add one to give your agent conversations to be tested\u00a0on."
        }
        steps={LIST_ITEMS}
        sx={{ pt: underHeader ? LIST_EMPTY_PT_NO_TABS : "min(16vh, 160px)" }}
        action={
          <>
            <Button
              variant="contained"
              color="primary"
              size="small"
              startIcon={<Iconify width={20} icon="solar:add-linear" />}
              disabled={
                !RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role]
              }
              // A disabled button stays readable: secondary text on the
              // theme's disabled fill, not the faint disabled text.
              sx={{
                "&.Mui-disabled": {
                  color: "text.secondary",
                  bgcolor: "action.disabledBackground",
                },
              }}
              onClick={handleAddScenario}
            >
              Add scenario
            </Button>
            {/* The look of EmptyLayout's own docs link. */}
            <Link
              component="button"
              type="button"
              underline="hover"
              onClick={() => setVideoOpen(true)}
              sx={{
                fontSize: 13,
                lineHeight: "20px",
                color: "text.secondary",
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
              }}
            >
              Watch how it works
              <Iconify icon="solar:arrow-right-up-linear" width={14} />
            </Link>
          </>
        }
      />

      <ClosableDialog
        open={videoOpen}
        onClose={() => setVideoOpen(false)}
        fullWidth
        maxWidth="md"
      >
        <DialogTitle>{VIDEO_TITLE}</DialogTitle>
        <DialogContent>
          <Box
            sx={{
              position: "relative",
              paddingBottom: "56.25%",
              height: 0,
              width: "100%",
            }}
          >
            <ExternalContentFrame
              src={VIDEO_URL}
              title={VIDEO_TITLE}
              frameBorder="0"
              loading="lazy"
              allow="clipboard-write"
              allowFullScreen
              style={{
                position: "absolute",
                top: 0,
                left: 0,
                width: "100%",
                height: "100%",
                colorScheme: "light",
                borderRadius: "8px",
              }}
            />
          </Box>
        </DialogContent>
      </ClosableDialog>
    </>
  );
};

SimulationScenarioEmptyScreen.propTypes = { underHeader: PropTypes.bool };

export default SimulationScenarioEmptyScreen;
