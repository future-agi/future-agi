// The tab bar's name for its own width (ObserveTabBar).
export const BAR = "observe-bar";

// On a tab's icon: where the bar is narrow, the names alone leave its toolbar
// room on the same line.
export const hideInNarrowBar = {
  [`@container ${BAR} (max-width: 1140px)`]: { display: "none" },
};
