import { useEffect, useRef, useState } from "react";

/** The job is read again after each of these pauses, about a minute in all. */
const PAUSES_MS = [700, 1500, 3000, 6000, 12_000, 30_000];

/**
 * "Run now" only queues a run of a cron job. The function that this gives takes
 * the job as it was before: the jobs are read again until that run has ended,
 * and `onEnd` gets the job's id then.
 */
export function useFollowedRun(read, onEnd) {
  const [before, setBefore] = useState(null);
  const latest = useRef(null);
  latest.current = { read, onEnd };

  useEffect(() => {
    if (!before) return undefined;
    let isOver = false;
    let timer;
    const lookAfter = (step) => {
      timer = setTimeout(async () => {
        const jobs = await latest.current.read();
        if (isOver) return;
        const job = jobs?.find(({ id }) => id === before.id);
        if (job && !job.running && job.lastRunAt !== before.lastRunAt)
          latest.current.onEnd(before.id);
        else if (step + 1 < PAUSES_MS.length) lookAfter(step + 1);
      }, PAUSES_MS[step]);
    };
    lookAfter(0);
    return () => {
      isOver = true;
      clearTimeout(timer);
    };
  }, [before]);

  return ({ id, lastRunAt }) => setBefore({ id, lastRunAt });
}
