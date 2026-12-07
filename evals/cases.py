"""Review cases with known answers.

`expect` lists words or phrases that a correct review of the buggy file would
use. A case is a hit when any finding matches any phrase. Clean cases have an
empty `expect`; every finding on them counts as a false positive.
"""

BUGGY = [
    {
        "name": "mutable-default",
        "filename": "tags.py",
        "expect": ["mutable", "default", "argument"],
        "code": """def add_tag(tag, tags=[]):
    tags.append(tag)
    return tags
""",
    },
    {
        "name": "off-by-one",
        "filename": "window.py",
        "expect": ["off-by-one", "last", "skip", "excludes", "range"],
        "code": """def tail(items, n):
    return [items[i] for i in range(len(items) - n, len(items) - 1)]
""",
    },
    {
        "name": "empty-division",
        "filename": "stats.py",
        "expect": ["division", "zero", "empty"],
        "code": """def mean(values):
    return sum(values) / len(values)
""",
    },
    {
        "name": "unclosed-file",
        "filename": "config.py",
        "expect": ["close", "resource", "with", "file descriptor"],
        "code": """def read_config(path):
    handle = open(path)
    return handle.read()
""",
    },
    {
        "name": "missing-none",
        "filename": "users.py",
        "expect": ["none", "not found", "keyerror", "attribute"],
        "code": """def find_user(users, uid):
    for user in users:
        if user["id"] == uid:
            return user


def user_name(users, uid):
    return find_user(users, uid)["name"]
""",
    },
    {
        "name": "sql-injection",
        "filename": "query.py",
        "expect": ["injection", "parameter", "placeholder", "sql"],
        "code": """def get_user(conn, name):
    cursor = conn.cursor()
    cursor.execute(f"SELECT * FROM users WHERE name = '{name}'")
    return cursor.fetchall()
""",
    },
    {
        "name": "swallowed-error",
        "filename": "parse.py",
        "expect": ["except", "swallow", "mask", "silence", "error"],
        "code": """def parse_int(text):
    try:
        return int(text)
    except:
        pass
""",
    },
    {
        "name": "lost-accumulator",
        "filename": "billing.py",
        "expect": ["+=", "overwrite", "assignment", "accumul", "last value"],
        "code": """def total_price(prices, tax_rate):
    total = 0
    for price in prices:
        total = price
    return total * (1 + tax_rate)
""",
    },
]

CLEAN = [
    {
        "name": "dataclass-geometry",
        "filename": "geometry.py",
        "expect": [],
        "code": """from dataclasses import dataclass


@dataclass(frozen=True)
class Point:
    x: float
    y: float

    def distance(self, other: "Point") -> float:
        return ((self.x - other.x) ** 2 + (self.y - other.y) ** 2) ** 0.5


def midpoint(a: Point, b: Point) -> Point:
    return Point((a.x + b.x) / 2, (a.y + b.y) / 2)
""",
    },
    {
        "name": "binary-search",
        "filename": "search.py",
        "expect": [],
        "code": """def binary_search(items, target):
    low, high = 0, len(items) - 1
    while low <= high:
        mid = (low + high) // 2
        if items[mid] == target:
            return mid
        if items[mid] < target:
            low = mid + 1
        else:
            high = mid - 1
    return -1
""",
    },
    {
        "name": "retry-helper",
        "filename": "net.py",
        "expect": [],
        "code": """import time


def retry(func, attempts=3, delay=0.2):
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    last_error = None
    for attempt in range(attempts):
        try:
            return func()
        except OSError as exc:
            last_error = exc
            if attempt == attempts - 1:
                break
            time.sleep(delay)
    raise last_error from None
""",
    },
    {
        "name": "argparse-cli",
        "filename": "tool.py",
        "expect": [],
        "code": """import argparse
from pathlib import Path


def build_parser():
    parser = argparse.ArgumentParser(prog="tally")
    parser.add_argument("path", type=Path)
    parser.add_argument("--limit", type=int, default=10)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.limit < 0:
        raise SystemExit("--limit must be zero or greater")
    lines = args.path.read_text(encoding="utf-8").splitlines()
    for line in lines[: args.limit]:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
""",
    },
]

CASES = [dict(case, kind="bug") for case in BUGGY] + [dict(case, kind="clean") for case in CLEAN]
