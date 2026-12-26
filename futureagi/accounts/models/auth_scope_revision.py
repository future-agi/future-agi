from django.db import models


class AuthScopeRevision(models.Model):
    subject = models.UUIDField(primary_key=True)
    revision = models.UUIDField()

    @classmethod
    def for_subject(cls, subject):
        return models.Subquery(cls.objects.filter(pk=subject).values("revision")[:1])
