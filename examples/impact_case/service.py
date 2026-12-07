def display_name(user):
    """Return a display name, or None when the user has no name."""
    name = user.get("name")
    name = name.strip() if isinstance(name, str) else None
    return name
