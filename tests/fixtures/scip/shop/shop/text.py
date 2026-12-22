def strip(value):
    """The shop's own strip: drops a trailing currency sign."""
    return value.rstrip("$")
