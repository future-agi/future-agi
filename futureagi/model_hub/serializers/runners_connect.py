"""Bounded inputs and explicit public projections for connected runners."""

from rest_framework import serializers as s


class RunnerPageQuery(s.Serializer):
    limit = s.IntegerField(min_value=1, max_value=100, default=50)
    offset = s.IntegerField(min_value=0, max_value=1000000, default=0)


class RunnerEmptyQuery(s.Serializer):
    pass


class RunnerControlRequest(s.Serializer):
    action = s.ChoiceField(choices=("stop", "resume"))


class RunnerOwner(s.Serializer):
    id = s.UUIDField(allow_null=True)
    name = s.CharField()


class RunnerMachine(s.Serializer):
    id = s.UUIDField()
    name = s.CharField()
    status = s.ChoiceField(choices=("online", "stale", "offline"))
    last_seen_at = s.DateTimeField(allow_null=True)
    owner = RunnerOwner()
    you = s.BooleanField()
    may_use = s.BooleanField()
    agents = s.ListField(child=s.DictField())


class RunnerMachinePage(s.Serializer):
    results = RunnerMachine(many=True)
    count = s.IntegerField()
    limit = s.IntegerField()
    offset = s.IntegerField()
    has_more = s.BooleanField()


class RunnerMachinesResponse(s.Serializer):
    status = s.BooleanField()
    result = RunnerMachinePage()


class RunnerLine(s.Serializer):
    row_id = s.UUIDField()
    row_label = s.CharField()
    trial = s.IntegerField()
    at = s.DateTimeField(allow_null=True)
    code_sha = s.CharField(allow_blank=True)
    status = s.CharField()
    passed = s.BooleanField(allow_null=True)
    stopped = s.BooleanField()
    duration_ms = s.FloatField(allow_null=True)


class RunnerActivity(s.Serializer):
    run_id = s.UUIDField()
    run_label = s.CharField()
    state = s.CharField()
    machine = RunnerMachine()
    cooperative = s.BooleanField()
    total = s.IntegerField()
    done = s.IntegerField()
    left = s.IntegerField()
    running = s.IntegerField()
    failed = s.IntegerField()
    slots = s.IntegerField()
    sha = s.CharField(allow_blank=True)
    slot_rows = RunnerLine(many=True)
    lines = RunnerLine(many=True)
    count = s.IntegerField()
    limit = s.IntegerField()
    offset = s.IntegerField()
    has_more = s.BooleanField()


class RunnerActivityResponse(s.Serializer):
    status = s.BooleanField()
    result = RunnerActivity()
