import { useCallback, useEffect, useState } from "react";
import { SPEEDS } from "./browserSteps";

/*
  Which step the browser stage shows.

  A live run follows its newest step. A finished one can be replayed: Play
  walks the page and the action list forward, each step held for as long as it
  took (scaled by speed), and a tick jumps straight to a step.
*/
export default function useBrowserReplay({ task, stepIndex, live }) {
  const [at, setAt] = useState(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);

  useEffect(() => {
    setAt(null);
    setPlaying(false);
  }, [task?.id]);

  const last = Math.max(stepIndex, -1);
  const index = live || at == null ? last : Math.min(at, last);

  useEffect(() => {
    if (live || !playing) return undefined;
    if (index >= last) {
      setPlaying(false);
      return undefined;
    }
    const wait = Math.max(
      600,
      (task.steps[index + 1]?.duration || 800) / speed,
    );
    const id = setTimeout(() => setAt(index + 1), wait);
    return () => clearTimeout(id);
  }, [live, playing, index, last, speed, task.steps]);

  const toggle = useCallback(() => {
    if (live) return;
    if (!playing && index >= last) setAt(0);
    setPlaying((p) => !p);
  }, [live, playing, index, last]);

  const jump = useCallback(
    (i) => {
      if (!live) setAt(i);
    },
    [live],
  );

  const cycleSpeed = useCallback(
    () => setSpeed((s) => SPEEDS[(SPEEDS.indexOf(s) + 1) % SPEEDS.length]),
    [],
  );

  return {
    index,
    playing,
    speed,
    cycleSpeed,
    toggle,
    jump,
    /* The pointer shows while the run is being watched, not on a still. */
    watching: live || at != null,
  };
}
