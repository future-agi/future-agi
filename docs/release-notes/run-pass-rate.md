# One pass rate for every run

The runs list, the agent pages, the last run on My Environments and the run page
now all show the same pass rate for a run. It is calls that passed out of calls
that passed or failed, and the run page shows it as the first headline, **Pass
rate**.

An errored call counts as failed unless the error was the environment's on that
run's own linked hosted run. Linked environment errors are still left out of the
rate. Because of this, a run with unlinked errors now reads lower on the lists
than it used to. For example, a run with 2 passes, 1 linked environment error and
1 unlinked error now reads **66.67%** (2 of 3), where the list used to show
**100%**.

The trial reliability is still shown, labelled **Reliability (errors
excluded)**. It leaves out errored trials the agent did not cause, inconclusive
trials, and trials that did not start from the seeded records, so it can read
higher than the pass rate.
