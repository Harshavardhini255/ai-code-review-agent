from pathlib import Path

from ai_code_review_agent.impact import (
    analyze_diff,
    estimate_tokens,
    functions_in,
    impact_context,
    module_name,
    parse_diff,
    parse_diff_ranges,
)

FIXTURE = Path(__file__).resolve().parent.parent / "examples" / "impact_case"


def test_parse_diff_ranges_reads_new_side_lines():
    diff = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,4 +1,6 @@\n"
        " def f():\n"
        "+    pass\n"
        "@@ -20,3 +22,2 @@\n"
        "-    old()\n"
    )
    assert parse_diff_ranges(diff) == {"app.py": [(1, 6), (22, 23)]}


def test_parse_diff_ranges_handles_multiple_files_and_deletions():
    diff = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -2 +2 @@\n"
        "-x = 1\n"
        "+x = 2\n"
        "diff --git a/old.py b/old.py\n"
        "--- a/old.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-gone()\n"
    )
    assert parse_diff_ranges(diff) == {"a.py": [(2, 2)]}


def test_parse_diff_tracks_added_lines():
    diff = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,4 @@\n"
        " one\n"
        "+two\n"
        "+three\n"
        " four\n"
    )
    change = parse_diff(diff)["app.py"]
    assert change.ranges == [(1, 4)]
    assert change.added == [(2, 3)]


def test_fully_added_functions_are_listed_but_not_repeated(tmp_path):
    (tmp_path / "new.py").write_text("def fresh():\n    return 1\n", encoding="utf-8")
    diff = (
        "diff --git a/new.py b/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/new.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def fresh():\n"
        "+    return 1\n"
    )
    impact = analyze_diff(diff, root=tmp_path)
    assert [(f.name, f.added) for f in impact.changed] == [("fresh", True)]
    context = impact_context(impact)
    assert "fresh (new.py:1-2, fully visible in the diff)" in context
    assert "### Changed: new.py::fresh" not in context


def test_partially_added_function_body_is_still_sent():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    impact = analyze_diff(diff, root=FIXTURE)
    assert impact.changed[0].added is False
    assert "### Changed: service.py::display_name" in impact_context(impact)


def test_functions_in_qualifies_nested_and_methods():
    source = (
        "class Store:\n"
        "    def save(self):\n"
        "        def flush():\n"
        "            return 1\n"
        "        return flush()\n"
        "\n"
        "\n"
        "def top():\n"
        "    pass\n"
    )
    functions = {f.name: (f.start, f.end) for f in functions_in(source, "store.py")}
    assert functions == {"Store.save": (2, 5), "Store.save.flush": (3, 4), "top": (8, 9)}


def test_module_name_normalises_paths():
    assert module_name("pkg/mod.py") == "pkg.mod"
    assert module_name("pkg/__init__.py") == "pkg"
    assert module_name("single.py") == "single"


def test_estimate_tokens_is_one_quarter_of_length():
    assert estimate_tokens("a" * 400) == 100
    assert estimate_tokens("") == 1


def test_analyze_diff_finds_changed_function_and_caller():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    impact = analyze_diff(diff, root=FIXTURE)
    assert [(f.path, f.name) for f in impact.changed] == [("service.py", "display_name")]
    assert [(c.path, c.function, c.target, c.line) for c in impact.callers] == [
        ("caller.py", "greet", "display_name", 5)
    ]
    assert impact.files == ["service.py", "caller.py"]
    assert not impact.truncated


def test_impact_context_includes_caller_source():
    diff = (FIXTURE / "change.diff").read_text(encoding="utf-8")
    context = impact_context(analyze_diff(diff, root=FIXTURE))
    assert context.startswith("# Impact analysis")
    assert "### Changed: service.py::display_name" in context
    assert "### Caller: caller.py::greet" in context
    assert "Hello, " in context


def test_analyze_diff_ignores_non_python_files():
    diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    impact = analyze_diff(diff, root=FIXTURE)
    assert impact.empty


def test_recursive_calls_are_not_callers(tmp_path):
    (tmp_path / "loop.py").write_text("def walk(node):\n    return walk(node)\n", encoding="utf-8")
    diff = (
        "diff --git a/loop.py b/loop.py\n"
        "--- a/loop.py\n"
        "+++ b/loop.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def walk(node):\n"
        "-    return node\n"
        "+    return walk(node)\n"
    )
    impact = analyze_diff(diff, root=tmp_path)
    assert [f.name for f in impact.changed] == ["walk"]
    assert impact.callers == []


def test_package_init_relative_imports_resolve(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from .service import display_name\n\n\n"
        "def run(user):\n"
        "    return display_name(user)\n",
        encoding="utf-8",
    )
    (package / "service.py").write_text(
        "def display_name(user):\n"
        "    return user['name']\n",
        encoding="utf-8",
    )
    diff = (
        "diff --git a/pkg/service.py b/pkg/service.py\n"
        "--- a/pkg/service.py\n"
        "+++ b/pkg/service.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def display_name(user):\n"
        "-    return user['name']\n"
        "+    return user.get('name')\n"
    )
    impact = analyze_diff(diff, root=tmp_path)
    assert [f.name for f in impact.changed] == ["display_name"]
    assert [(c.path, c.function, c.target) for c in impact.callers] == [
        ("pkg/__init__.py", "run", "display_name")
    ]


def test_method_callers_are_resolved_by_class(tmp_path):
    (tmp_path / "store.py").write_text(
        "class Store:\n"
        "    def save(self):\n"
        "        return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from store import Store\n\n\n"
        "def handle(store):\n"
        "    return store.save()\n",
        encoding="utf-8",
    )
    diff = (
        "diff --git a/store.py b/store.py\n"
        "--- a/store.py\n"
        "+++ b/store.py\n"
        "@@ -2,2 +2,2 @@\n"
        "     def save(self):\n"
        "-        return 0\n"
        "+        return 1\n"
    )
    impact = analyze_diff(diff, root=tmp_path)
    assert [f.name for f in impact.changed] == ["Store.save"]
    assert [(c.path, c.function, c.target) for c in impact.callers] == [
        ("api.py", "handle", "Store.save")
    ]
