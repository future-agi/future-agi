import { createJSONStorage, persist } from "zustand/middleware";
import { create } from "src/utils/zustand";

/**
 * How this person likes the session screen: kept in this browser, and gone
 * with a logout.
 *
 * - `width`: how wide the screen was pulled, in px; null: the usual width.
 * - `figure`: what the lines of the turns show: "duration", "cost" or
 *   "tokens"; null: the first there is.
 * - `annotating`: the label form stays open from session to session. It is
 *   remembered for Observe's Sessions only.
 * - `reading`: whether Observe shows the AI's reading of a session. Insights
 *   always does.
 */
export const useScreenChoices = create(
  persist(
    (set) => ({
      width: null,
      figure: null,
      annotating: false,
      reading: true,
      setReading: (reading) => set({ reading }),
      setWidth: (width) => set({ width }),
      setFigure: (figure) => set({ figure }),
      setAnnotating: (annotating) => set({ annotating }),
    }),
    {
      name: "session-screen",
      version: 1,
      storage: createJSONStorage(() => localStorage),
      partialize: ({ width, figure, annotating, reading }) => ({
        width,
        figure,
        annotating,
        reading,
      }),
    },
  ),
);
