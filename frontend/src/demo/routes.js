/* Every sample answer, by area. The first match wins. */
import { accountRoutes } from "./data/account";
import { keyRoutes } from "./data/keys";
import { libraryRoutes } from "./data/library";
import { observeRoutes } from "./data/observe";
import { activeWorkRoutes } from "./data/simulate/activeWork";
import { agentRoutes } from "./data/simulate/agents";
import { compareRoutes } from "./data/simulate/compare";
import { connectRoutes } from "./data/simulate/connect";
import { environmentRoutes } from "./data/simulate/environments";
import { epochRoutes } from "./data/simulate/epochs";
import { imageWorldRoutes } from "./data/simulate/imageWorlds";
import { readinessRoutes } from "./data/simulate/readiness";
import { releaseRoutes } from "./data/simulate/releases";
import { runLiveRoutes } from "./data/simulate/runLive";
import { runRoutes } from "./data/simulate/runs";
import { scenarioRoutes } from "./data/simulate/scenarios";
import { sourceRoutes } from "./data/simulate/sources";
import { trainingRoutes } from "./data/simulate/training";
import { versionRoutes } from "./data/simulate/versions";

export const ROUTES = [
  ...accountRoutes,
  ...keyRoutes,
  ...libraryRoutes,
  ...observeRoutes,
  ...activeWorkRoutes,
  ...connectRoutes,
  ...imageWorldRoutes,
  ...readinessRoutes,
  ...releaseRoutes,
  ...runLiveRoutes,
  ...runRoutes,
  ...compareRoutes,
  ...epochRoutes,
  ...trainingRoutes,
  ...scenarioRoutes,
  ...versionRoutes,
  ...sourceRoutes,
  ...agentRoutes,
  ...environmentRoutes,
];
