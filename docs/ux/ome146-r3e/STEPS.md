# OME-146 r3E shots, light theme, viewport height 900

Taken in headless Chromium from a component harness that mounts the real
ObserveTabBar and ObserveToolbar (portalled into the tab row) inside the app
theme and a copy of the dashboard shell (200px side nav from md, 48px top bar
below md). Network is off; 3 saved views are preloaded; the Trace tab is
active. Tree: ome-146/seal-fixes-r3e.

| file | steps |
|---|---|
| traces-toolbar-360-light.png | Trace tab, 3 saved views, 360 wide: toolbar in 3 lines, search beside Trace/Spans |
| traces-toolbar-390-light.png | same at 390: toolbar in 2 lines, search fills the first line |
| traces-toolbar-1440-light.png | same at 1440: same layout as before this change |
| view-tab-keyboard-close-390-light.png | 390 wide, press Tab until the close (x) of the inactive saved view "Errors last week" has focus |
| view-tab-keyboard-close-1440-light.png | same at 1440 |

In every shot the page has no sideways scroll (document scrollWidth equals the
viewport width; main scrollWidth minus clientWidth is 0).
