def parse_valdation_error(e):
    errors = []
    for field, _messages in e.message_dict.items():
        errors.append(f"{field}: is in_valid")

    return errors


def parse_serialized_errors(serializer):
    errors = serializer.errors
    # Some callers consume a list. Only return a field mapping when the
    # serializer designates a primary error for the API response.
    primary = getattr(serializer, "structured_error_field", None)
    if primary is not None and primary in errors:
        return {primary: errors[primary]}

    error_fields = []
    for field in errors.items():
        error_fields.append(f"{field} is invalid")

    return error_fields
