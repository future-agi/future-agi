from django.db import migrations, models


class Migration(migrations.Migration):
    """InstantEvalRow.excerpt_unavailable: the excerpt's source input could
    not be read in full, so no preview is stored or searched as the excerpt.

    The column has a database default equal to its Python one, so a build
    from before this migration still inserts rows during a rollout and after
    a rollback. Adding a column with a constant default is a catalog-only
    change; existing rows read false.
    """

    dependencies = [("tracer", "0152_traceinvestigationfinding_omega_rca")]

    operations = [
        migrations.AddField(
            model_name="instantevalrow",
            name="excerpt_unavailable",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
