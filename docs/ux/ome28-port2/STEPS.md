# OME-28 port r2 walk

Standalone stack at the branch tip, light theme, UTC. Viewports 1440x900 and 390x844.

## 1. Span list pager

- 01-span-list-pager-1440.png
- 01-span-list-pager-390.png

Pager rects (Results per page, range, Next page), from pager-rects.json:

- trace-list-pager 1440x900: pager bottom 763.8, right 1405; dashboard content bottom 844; window 1440x900; inside viewport true, inside dashboard true
- trace-list-pager 390x844: pager bottom 699.6, right 366; dashboard content bottom 788; window 390x844; inside viewport true, inside dashboard true
- span-list-pager 1440x900: pager bottom 763.8, right 1405; dashboard content bottom 844; window 1440x900; inside viewport true, inside dashboard true
- span-list-pager 390x844: pager bottom 699.6, right 366; dashboard content bottom 788; window 390x844; inside viewport true, inside dashboard true

## 2. Eval run time

- 02-evals-run-time-1440.png
- 02-evals-run-time-390.png

The child span's Evals table lists both runs, each with its own run time in the drawer's time format (for example Nov 28, 2026 01:22:03 UTC, as Start time above it).
