import { paths } from "src/routes/paths";

export const EXECUTION_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/runs/:testId/:executionId`,
  end: false,
};
export const IMPROVEMENT_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/improvements/:fixId`,
  end: false,
};
export const COMPARE_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/compare`,
};
