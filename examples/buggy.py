def calculate_average(numbers):
    total = 0
    for n in numbers:
        total += n
    return total / len(numbers)


def get_user_age(users, user_id):
    for user in users:
        if user["id"] == user_id:
            return user["age"]
    # missing: what happens when user is not found?


def divide(a, b):
    return a / b  # missing zero check


def read_config(path):
    f = open(path, "r")
    data = f.read()
    return data  # file handle never closed


def find_item(items, target):
    # off-by-one: skips last element
    for i in range(0, len(items) - 1):
        if items[i] == target:
            return i
    return -1
