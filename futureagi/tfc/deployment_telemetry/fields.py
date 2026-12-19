from django.db import models


class FixedCharField(models.CharField):
    """Use SQL CHAR rather than VARCHAR for fixed-width protocol values."""

    def db_type(self, connection):
        return f"char({self.max_length})"
