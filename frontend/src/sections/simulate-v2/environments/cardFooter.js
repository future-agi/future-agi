/*
  What a catalogue card says under its tagline: quiet tags (where it comes
  from, Locked, Subset) and one count line — size, splits, RL access. Kept
  to one line so the card is no taller than a template card.
*/
import { isRlEnv } from "../_mock/release";

const SPLIT_LABEL = { train: "Train", validation: "Validation", test: "Test" };

export const splitsLineOf = (world) => {
  const sp = world.splits;
  if (!sp) return null;
  if (world.testOnly) return "Test only · no training";
  return ["train", "validation", "test"]
    .filter((k) => sp[k])
    .map((k) => `${SPLIT_LABEL[k]} ${sp[k]}`)
    .join(" · ");
};

export const cardFooterOf = (world, count) => {
  if (world.readiness === "access" && world.release?.owner)
    return {
      tags: [],
      line: `Ask ${world.release.owner.name} · ${world.release.owner.role}`,
    };
  const tags = [
    world.host &&
      (world.host.name.startsWith("GitHub") ? "GitHub" : world.host.name),
    world.locked && "Locked",
    world.subset && "Subset",
  ].filter(Boolean);
  const entry = world.entry;
  /* A world outside the catalogue has no release: its scenarios and domain. */
  if (!entry)
    return {
      tags: [],
      line: [count != null && `${count} scenarios`, world.domainLabel]
        .filter(Boolean)
        .join(" · "),
    };
  const size = world.splits
    ? Object.values(world.splits).reduce((n, v) => n + (Number(v) || 0), 0)
    : count;
  const short = tags.length > 0;
  /* Voice worlds have no RL training (the backend refuses voice), so no RL line at all. */
  const rl =
    entry && isRlEnv(world)
      ? world.rl
        ? short
          ? "RL"
          : "RL training"
        : short
          ? "No RL"
          : "No RL training yet"
      : null;
  const line = [size != null && `${size} tasks`, splitsLineOf(world), rl]
    .filter(Boolean)
    .join(" · ");
  return { tags, line };
};
