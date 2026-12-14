"""A run's pass rate as its run page and compare read it, served on the lists that show the run."""

from rest_framework import serializers


class GradedPassFieldsSerializer(serializers.Serializer):
    graded_passed = serializers.IntegerField(help_text="Calls that passed.")
    graded_measured = serializers.IntegerField(
        help_text="Calls that passed or failed: the pass rate's base. An errored call counts as failed unless it is "
        "an environment error on its linked hosted run; inconclusive and unscored calls are counted apart."
    )
    graded_pass_rate = serializers.FloatField(
        allow_null=True,
        help_text="Calls passed over calls that passed or failed, as a percent to two places: the run page's and "
        "compare's pass rate. Null when no call passed or failed.",
    )
