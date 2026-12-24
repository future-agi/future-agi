import { iconExists } from "src/components/iconify/offline";

/**
 * The icon to draw for a saved skill: its own when the app ships it, else the
 * fallback. Skill.icon is free text, so it can name an icon that isn't bundled.
 * Pass the fallback as a literal: the icon plugin bundles the names it reads
 * in the calling file.
 */
export function skillIcon(icon, fallback) {
  const name = typeof icon === "string" ? icon.trim() : "";
  // Icon also accepts the legacy "mdi-star" spelling of "mdi:star".
  const key = name.includes(":") ? name : name.replace(/^([a-z0-9]+)-/, "$1:");
  return iconExists(key) ? key : fallback;
}
