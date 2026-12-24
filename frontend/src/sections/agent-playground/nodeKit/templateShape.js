// Palette cards of served node templates. The API sends complete
// presentation and availability blocks (it owns the defaults); this only
// reads them. No React and no registry imports, so the API module can use it.
import { resolveNodeColor, resolveNodeIcon } from "./icons";

/** Title, description, icon and colour of a served template. */
export const templateCopy = (template) => ({
  title: template.display_name,
  description: template.description,
  icon: resolveNodeIcon(template.presentation.icon),
  color: resolveNodeColor(template.presentation.color),
});

/** One node-templates entry → the NodeCard shape the palette renders. */
const templateToPaletteCard = (template) => ({
  id: template.name,
  node_template_id: template.id,
  order: template.presentation.palette_order,
  ...templateCopy(template),
});

/** Palette cards for the templates the server lists for the palette. */
export const templatesToPaletteCards = (templates = []) =>
  templates.filter((t) => t.availability.palette).map(templateToPaletteCard);
