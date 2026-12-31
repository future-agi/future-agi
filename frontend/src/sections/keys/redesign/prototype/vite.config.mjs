// The Keys page redesign on sample data. From frontend/:
//   yarn vite --config src/sections/keys/redesign/prototype/vite.config.mjs
import path from "node:path";
import { fileURLToPath } from "node:url";
import { offlineIconPlugin } from "../../../../../scripts/offline-icon-plugin.mjs";
import walkConfig from "../../view/__tests__/walk/vite.config.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const frontend = path.resolve(here, "../../../../..");

// The app's icon plugin looks for its icon data under Vite's root, which is
// this folder here.
const icons = offlineIconPlugin();
const appIcons = {
  ...icons,
  configResolved({ mode, command }) {
    icons.configResolved({ root: frontend, mode, command });
  },
};

export default {
  ...walkConfig,
  root: here,
  cacheDir: path.join(frontend, "node_modules/.vite-keys"),
  logLevel: "info",
  plugins: [appIcons, ...walkConfig.plugins],
  resolve: {
    alias: [
      {
        find: /^@iconify\/react$/,
        replacement: path.join(frontend, "src/components/iconify/offline.jsx"),
      },
      ...walkConfig.resolve.alias,
    ],
  },
  define: {
    ...walkConfig.define,
    // Never called (stubApi.js answers every request); it makes the CLI
    // commands read as they do on the hosted app.
    "import.meta.env.VITE_HOST_API": JSON.stringify(
      "https://api.futureagi.com",
    ),
  },
  server: { ...walkConfig.server, port: 3040, strictPort: true },
  optimizeDeps: { entries: [path.join(here, "main.jsx")] },
};
