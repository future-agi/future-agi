import { Box, Button } from "@mui/material";
import React, { useState } from "react";
import Iconify from "src/components/iconify";
import { Events, trackEvent } from "src/utils/Mixpanel";
import PropTypes from "prop-types";

import NewProjectDrawer from "../NewProject/NewProjectDrawer";
import SvgColor from "src/components/svg-color";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const ProjectRightSection = ({ isObserve }) => {
  const { role } = useAuthContext();
  const canWrite =
    RolePermission.OBSERVABILITY[PERMISSIONS.CREATE_EDIT_PROJECT][role];
  const [open, setOpen] = useState(false);

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1.5,
      }}
    >
      {/* <DevelopeSearch
        experimentSearch={projectExperimentSearch}
        setExperimentSearch={setProjectExperimentSearch}
        observeSearch={projectObserveSearch}
        setObserveSearch={setProjectObserveSearch}
        onSearchClick={() => {
          trackEvent(Events.searchProjectClicked);
        }}
      /> */}
      <Button
        variant="outlined"
        startIcon={<SvgColor src="/assets/icons/ic_docs_single.svg" />}
        component="a"
        href={
          isObserve
            ? "https://docs.futureagi.com/docs/observe"
            : "https://docs.futureagi.com/docs/prototype/"
        }
        target="_blank"
        rel="noopener noreferrer"
      >
        View Docs
      </Button>
      {canWrite && (
        <Button
          variant="contained"
          color="primary"
          startIcon={
            <Iconify
              // @ts-ignore
              icon="solar:add-linear"
              color="inherit"
              width="20px"
            />
          }
          onClick={() => {
            setOpen(true);
            trackEvent(Events.newProjectClicked);
          }}
        >
          {!isObserve ? "Add Prototype" : "Add Project"}
        </Button>
      )}
      <NewProjectDrawer open={open} onClose={() => setOpen(false)} />
    </Box>
  );
};

ProjectRightSection.propTypes = {
  isObserve: PropTypes.bool,
};

export default ProjectRightSection;
