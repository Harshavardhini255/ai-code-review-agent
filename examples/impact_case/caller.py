from service import display_name


def greet(user):
    label = display_name(user)
    return "Hello, " + label
