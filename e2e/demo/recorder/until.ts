// Waiting for a result while something in between may ask to be pressed: the approve button of a sign-in, an
// approval of an agent. Nobody knows when it comes, or whether it comes at all.
export interface Between { ready(): Promise<boolean>; press(): Promise<void> }
export interface Pace { timeout: number; every?: number; again?: number }

/** Resolves as soon as the result is there, or at the end of the time; the caller checks the result itself.
 *  `again`: how long a pressed control may stay before it counts as a new one. Until then it is not pressed twice. */
export async function untilShown(result: () => Promise<boolean>, between: Between, { timeout, every = 250, again = 15_000 }: Pace): Promise<void> {
  const end = Date.now() + timeout;
  let pressed = 0;
  while (Date.now() < end && !(await result())) {
    if (!(await between.ready())) pressed = 0;
    else if (!pressed || Date.now() - pressed > again) { pressed = Date.now(); await between.press(); }
    await new Promise((next) => setTimeout(next, every));
  }
}
