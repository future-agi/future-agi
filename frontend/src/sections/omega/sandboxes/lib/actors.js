/**
 * Who did an Activity entry, in words: "You", or the name that the person has
 * in the organization. The server sends both; its ids and the names of its own
 * parts never reach the page. Work that it did by itself reads as "Automatic"
 * ("Automatic (idle)" for the idle hibernation). An older server names nobody,
 * and somebody who left has no name any more: "Workspace member".
 */
export function actorWords({ actor, actorName, byYou }) {
  if (byYou === true) return "You";
  if (typeof actorName === "string" && actorName.trim()) return actorName;
  if (typeof actor !== "string" || actor === "") return actor;
  if (actor.startsWith("system:"))
    return /idle|reap/i.test(actor) ? "Automatic (idle)" : "Automatic";
  return "Workspace member";
}

/** Activity lines with the actor in words; the raw id never reaches the page. */
export function withActorWords(lines) {
  if (!Array.isArray(lines)) return lines;
  return lines.map(({ actorName: _name, byYou: _you, ...line }, index) => ({
    ...line,
    actor: actorWords(lines[index]),
  }));
}
