import type { ComponentType } from "react";
import SwitchPromptJs from "../readiness/SwitchPrompt";
import type { RunFix, Version, VersionPicks } from "./runDialog.types";
import type useRunVersions from "./useRunVersions";

const FIXED_PIECES = ["environment", "suite"] as const;
type FixedPiece = (typeof FIXED_PIECES)[number];

// Its `exclude = null` default reads as the type `null` from here.
const SwitchPrompt = SwitchPromptJs as unknown as ComponentType<{
  envId: string;
  piece: FixedPiece;
  picks: VersionPicks;
  saved: Version;
  keys: string[] | null;
  exclude: string[] | null;
  trials: number;
  enabled: boolean;
  onSwitch: () => void;
  onKeep: () => void;
}>;

/** The versions a fix saved over an older pick, each offered until it is turned down. */
export default function SwitchPrompts({
  envId,
  versions,
  fixRun,
  kept,
  scenarioIds,
  selectionKeys,
  leftOut,
  trials,
  enabled,
  onSwitch,
  onKeep,
}: {
  envId: string;
  versions: ReturnType<typeof useRunVersions>;
  fixRun: RunFix | null;
  // Per piece, the fix's saved version whose switch prompt was turned down.
  kept: VersionPicks;
  scenarioIds?: string[];
  selectionKeys: string[] | null;
  leftOut: string[] | null;
  trials: number;
  enabled: boolean;
  onSwitch: (piece: FixedPiece, id: string) => void;
  onKeep: (piece: FixedPiece, id: string) => void;
}) {
  const { options, picks } = versions;
  const targets = FIXED_PIECES.flatMap((piece) => {
    const savedId = fixRun?.saved?.[piece]?.id;
    const picked = options[piece].find((one) => one.id === picks[piece]);
    const saved = options[piece].find((one) => one.id === savedId);
    const older =
      picked && saved && new Date(picked.createdAt) < new Date(saved.createdAt);
    return older && kept[piece] !== saved.id ? [{ piece, saved }] : [];
  });
  return (
    <>
      {targets.map(({ piece, saved }) => (
        <SwitchPrompt
          key={piece}
          envId={envId}
          piece={piece}
          picks={picks}
          saved={saved}
          // Another suite may hold scenarios this one lacks.
          keys={piece === "suite" ? scenarioIds ?? null : selectionKeys}
          exclude={piece === "suite" ? null : leftOut}
          trials={trials}
          enabled={enabled}
          onSwitch={() => onSwitch(piece, saved.id)}
          onKeep={() => onKeep(piece, saved.id)}
        />
      ))}
    </>
  );
}
