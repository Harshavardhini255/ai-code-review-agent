def average(values):
    return sum(values) / len(values)


def load(path):
    f = open(path)
    return f.read()
