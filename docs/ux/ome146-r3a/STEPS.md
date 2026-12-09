# OME-146 r3A shots (rows 32/33), light theme, viewport height 900

Taken in headless Chromium from a component harness that mounts the real
ObserveTabBar and ObserveToolbar (portalled into the tab row) inside the app
theme and a copy of the dashboard shell (200px side nav from md, 48px top bar
below md). Network is off; saved views are preloaded. Tree: ome-146/seal-fixes-r3a.

| file | steps |
|---|---|
| 32a-traces-toolbar-390-light.png | Trace tab, no saved views, 390 wide |
| 32a-traces-toolbar-1440-light.png | Trace tab, no saved views, 1440 wide |
| 32b-traces-toolbar-saved-views-390-light.png | Trace tab active, 3 saved views, 390 wide |
| 32b-traces-toolbar-saved-views-1440-light.png | Trace tab active, 3 saved views, 1440 wide |
| 32c-more-menu-open-390-light.png | Trace tab, 390 wide, tap the "More" (three dots) button: Bookmarked and Display |
| 33a-save-view-popover-390-light.png | 4 saved views, the long-named view applied, view changed, tap "+": Save view popover |
| 33a-save-view-popover-1440-light.png | same at 1440 |
| 33b-applied-view-after-reload-390-light.png | 5 saved views, fresh load with "Customer support escalations Q3 review" applied, 390 wide |
| 33b-applied-view-after-reload-1440-light.png | same at 1440 |

In every shot the page has no sideways scroll (document scrollWidth equals the
viewport width; main scrollWidth minus clientWidth is 0).
