import React from "react";
import ProjectWrapperView from "src/sections/project/ProjectWrapperView";
import { ClassicDensity } from "src/theme/classic-density";

const ProjectWrapper = () => {
  return (
    // The projects list keeps its pre-density look (8px spacing).
    <ClassicDensity>
      <ProjectWrapperView />
    </ClassicDensity>
  );
};

export default ProjectWrapper;
