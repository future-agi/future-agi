# Stored baselines

One `<journey>.json` per journey, written by `scale_check.py lock` from five clean runs of `dev`
and checked in with a reviewed change. None is stored yet: until the scale stack has run each
journey five times, a run is judged by the absolute gates only and its report says so.

A file here is labelled with the `implementation` and `version` it was measured on. Do not edit one
by hand; lock a new one (`lock ... --replace`) and review the diff.
