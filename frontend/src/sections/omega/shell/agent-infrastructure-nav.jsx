import Box from "@mui/material/Box";

import { paths } from "src/routes/paths";
import { dsRadius } from "src/theme/ds-tokens";
import { omegaNavIcon } from "./icons";
import { OMEGA_PRODUCT, PRODUCT_BADGE } from "./rollout";

// Future AGI's own sidebar gains its developer entries (Studio, Deployments,
// Sandboxes, as LangSmith does, and the Omega Hub), in one group placed right
// after BUILD. The nav-section components render the
// subheader in title case, like the host's other groups.

export const AGENT_INFRASTRUCTURE_SUBHEADER = "Agent infrastructure";
const BUILD_SUBHEADER = "BUILD";

// The one label for a built product this deployment withholds, never a
// promise about when it arrives.
export const NOT_AVAILABLE_IN_DEPLOYMENT = "Not available in this deployment";

// Compact label for a self-hosted product that is admitted but still needs
// host-side setup (e.g. Deployments with no deployment engine or Sandboxes
// with no sandbox host configured).
export const SETUP_REQUIRED_LABEL = "Set up";

function navBadge(label, props) {
  return (
    <Box
      component="span"
      {...props}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: 0.5,
        borderRadius: `${dsRadius.sm}px`,
        bgcolor: "action.hover",
        color: "text.secondary",
        fontSize: 10,
        fontWeight: 500,
        lineHeight: "16px",
        whiteSpace: "nowrap",
      }}
    >
      {label}
    </Box>
  );
}

const setupNavBadge = () =>
  navBadge(SETUP_REQUIRED_LABEL, { "data-testid": "nav-setup-badge" });

// The link keeps its title as its name; the label is read out as its
// description (NavItem's infoDescription).
const productNavBadge = (product) => ({
  info: navBadge(PRODUCT_BADGE[product], {
    "data-testid": "nav-product-badge",
    "aria-hidden": true,
  }),
  infoDescription: PRODUCT_BADGE[product],
});

// An informational sidebar row for a withheld product. Deliberate allowlist:
// no path, child route, or action survives. `info` is one plain line of text,
// not a badge: InertNavItem sets it on its own line under the title.
export function withheldNavRow({ title, icon }) {
  return {
    title,
    icon,
    inert: true,
    info: NOT_AVAILABLE_IN_DEPLOYMENT,
  };
}

const ITEMS = [
  {
    title: "Studio",
    path: paths.dashboard.studio,
    icon: omegaNavIcon("studio"),
    product: OMEGA_PRODUCT.STUDIO_TAB,
  },
  {
    title: "Deployments",
    path: paths.dashboard.deployments.root,
    icon: omegaNavIcon("deployments"),
    product: OMEGA_PRODUCT.DEPLOYMENTS,
  },
  {
    title: "Sandboxes",
    path: paths.dashboard.sandboxes.root,
    icon: omegaNavIcon("sandboxes"),
    product: OMEGA_PRODUCT.SANDBOXES,
  },
  {
    title: "Hub",
    path: paths.dashboard.hub.root,
    icon: omegaNavIcon("hub"),
    product: OMEGA_PRODUCT.HUB,
  },
];

// Working entries still require admission (or pause). The nav adds only
// informational rows for explicitly hosted-withheld Sandboxes/Deployments.
export function agentInfrastructureGroup(
  listed = () => true,
  { hostedWithheld = () => false, needsSetup = () => false } = {},
) {
  return {
    subheader: AGENT_INFRASTRUCTURE_SUBHEADER,
    items: ITEMS.flatMap(({ product, ...item }) => {
      if (listed(product)) {
        if (needsSetup(product)) return [{ ...item, info: setupNavBadge() }];
        return [
          PRODUCT_BADGE[product]
            ? { ...item, ...productNavBadge(product) }
            : item,
        ];
      }
      if (
        (product === OMEGA_PRODUCT.SANDBOXES ||
          product === OMEGA_PRODUCT.DEPLOYMENTS) &&
        hostedWithheld(product)
      ) {
        return [withheldNavRow(item)];
      }
      return [];
    }),
  };
}

// With the switch off, every path of this group shows the not-enabled page
// inside the app shell (routes/sections/omega.jsx). The group then keeps only
// the row of the page the user is on, so the sidebar still marks where they
// are; the other products stay out of the list. Returns that row's path, or
// null outside the group's paths.
export function agentInfrastructureOffPath(pathname = "") {
  const item = ITEMS.find(
    ({ path }) => pathname === path || pathname.startsWith(`${path}/`),
  );
  return item ? item.path : null;
}

function offGroup(offPath) {
  const item = offPath && ITEMS.find(({ path }) => path === offPath);
  if (!item) return null;
  const { title, path, icon } = item;
  return {
    subheader: AGENT_INFRASTRUCTURE_SUBHEADER,
    items: [{ title, path, icon }],
  };
}

function insertAfterBuild(sections, group) {
  const next = [...sections];
  const buildIndex = next.findIndex(
    (section) => section?.subheader === BUILD_SUBHEADER,
  );
  const insertAt = buildIndex === -1 ? next.length : buildIndex + 1;
  next.splice(insertAt, 0, group);
  return next;
}

// Returns a new section list with the group inserted after BUILD (or appended
// when BUILD is absent). With the flag off it adds only the current page's row
// (`options.offPath`, from agentInfrastructureOffPath), and otherwise returns
// the input untouched, as it does with neither an admitted product nor
// hosted-withheld information.
export function withAgentInfrastructure(
  sections,
  enabled,
  listed = () => true,
  options = {},
) {
  if (!enabled) {
    const current = offGroup(options.offPath);
    return current ? insertAfterBuild(sections, current) : sections;
  }
  const group = agentInfrastructureGroup(listed, options);
  if (group.items.length === 0) return sections;
  return insertAfterBuild(sections, group);
}
