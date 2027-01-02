// After these nothing more comes of a run. An error can be followed by more.
export const LAST_FRAMES = new Set(["done", "stopped", "cancelled"]);

// The server puts it into every frame of the turn, and a Stop names it. Not a
// secret, and crypto.randomUUID() is missing on a page without https.
export const newTurnId = () =>
  `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;

// What the page knows of the running turn of a chat. The store keeps one for each
// chat, for whichever of Falcon's places shows it: each has its own connection.
// - id: its name, null until the server says it of a turn that was not asked here.
// - isOver: it has ended, and nothing that still comes of it counts.
// - endedId: the turn whose end came before the chat was opened again.
// - isStopping: Stop was clicked, and the turn has not ended yet.
// - last: the highest number of a frame that was taken.
// - isBroken: the connection was lost in it, or the chat was opened while it ran, so
//   a frame can come twice or never. On the unbroken connection of the tab that
//   asked, each frame comes once and is taken, whatever its number.
export const newTurn = (known) => ({
  id: null,
  isOver: false,
  endedId: null,
  isStopping: false,
  last: 0,
  isBroken: false,
  ...known,
});

export const isOtherTurn = (turn, data) =>
  Boolean(turn?.id && data?.turn_id && turn.id !== data.turn_id);

// Whether a frame came too late: for a turn that is over, or for another one.
export const isLate = (turn, { type, seq, data }) =>
  type !== "reconnect_status" &&
  (isOtherTurn(turn, data) ||
    Boolean(turn?.isOver && (seq > 0 || LAST_FRAMES.has(type))));

export const endTurn = (turn) =>
  Object.assign(turn, { isOver: true, isStopping: false });
