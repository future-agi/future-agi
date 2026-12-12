from django.core.management.base import CommandError


def cloud_only_error(command_name: str) -> CommandError:
    return CommandError(
        f"{command_name} is a Cloud-only billing command and requires "
        "the ee.cloud package from Future AGI Cloud."
    )
