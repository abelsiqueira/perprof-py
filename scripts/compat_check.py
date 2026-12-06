"""Compare the behavior of two perprof installs, e.g. the PyPI release and the repo.

Run the same CLI cases and a public API dump against each install, then diff:

    python scripts/compat_check.py snapshot OLD_ENV/bin/python old.json
    python scripts/compat_check.py snapshot .venv/bin/python new.json
    python scripts/compat_check.py compare old.json new.json > report.md

Uses only the standard library, so any Python can run it. Inputs come from this
repo (perprof/examples, tests), so both installs read the same files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INPUTS = [
    *sorted((REPO / "perprof" / "examples").glob("*.table")),
    REPO / "perprof" / "examples" / "hs.subset",
    *sorted((REPO / "tests").glob("*.sample")),
    *sorted((REPO / "tests").glob("*.subset")),
]
# Output files compared by content; anything else only by existence.
TEXT_SUFFIXES = {".tex", ".txt", ".csv"}

AB = ["alpha.table", "beta.table"]
ABG = [*AB, "gamma.table"]

# (name, args). Text output (stdout, .tex) is compared exactly.
CASES: list[tuple[str, list[str]]] = [
    ("help", ["--help"]),
    ("no-backend", AB),
    ("no-files", ["--raw"]),
    ("missing-file", ["--raw", "alpha.table", "nope.table"]),
    ("raw-demo", ["--raw", "--demo"]),
    ("raw", ["--raw", *AB]),
    ("raw-3", ["--raw", *ABG]),
    ("table", ["--table", *ABG]),
    ("table-demo", ["--table", "--demo"]),
    ("tikz-tex", ["--tikz", "--tex", *AB, "-o", "out"]),
    ("tikz-tex-3", ["--tikz", "--tex", *ABG, "-o", "out"]),
    ("tikz-tex-standalone", ["--tikz", "--tex", "--standalone", *AB, "-o", "out"]),
    ("tikz-pdf-no-output", ["--tikz", "--pdf", *AB]),
    ("tikz-pdf", ["--tikz", "--pdf", *AB, "-o", "out"]),
    ("bokeh-html", ["--bokeh", *AB, "-o", "out"]),
    ("bokeh-default-name", ["--bokeh", *AB]),
    *[
        (f"mp-{fmt}", ["--mp", f"--{fmt}", *AB, "-o", "out"])
        for fmt in ["png", "eps", "pdf", "ps", "svg"]
    ],
    ("mp-default", ["--mp", *AB]),
    ("mp-tex-unsupported", ["--mp", "--tex", *AB, "-o", "out"]),
    ("bokeh-pdf-unsupported", ["--bokeh", "--pdf", *AB, "-o", "out"]),
    ("tikz-png-unsupported", ["--tikz", "--png", *AB, "-o", "out"]),
    ("overwrite-no-force", ["--tikz", "--tex", *AB, "-o", "alpha"]),
]
# Options, each checked on --raw (numbers) and --tikz --tex (plot text).
OPTIONS: list[tuple[str, list[str]]] = [
    ("semilog", ["--semilog"]),
    ("subset", ["--subset", "hs.subset"]),
    ("subset-empty", ["--subset", "empty.subset"]),
    ("subset-fantasy", ["--subset", "fantasy.subset"]),
    ("success", ["--success", "converged"]),
    ("maxtime", ["--maxtime", "1"]),
    ("mintime", ["--mintime", "0.01"]),
    ("compare-optimal", ["--compare", "optimalvalues"]),
    (
        "compare-optimal-unconstrained",
        ["--compare", "optimalvalues", "--unconstrained"],
    ),
    ("infeas-tol", ["--compare", "optimalvalues", "--infeasibility-tolerance", "1e-3"]),
    ("tau", ["--tau", "10"]),
    ("bw", ["--black-and-white"]),
    ("background", ["--background", "255,0,0"]),
    ("page-background", ["--page-background", "0,0,255"]),
    ("background-bad", ["--background", "255,0"]),
    ("title", ["--title", "My title"]),
    ("no-title", ["--no-title"]),
    ("labels", ["--xlabel", "X", "--ylabel", "Y"]),
    ("lang-pt", ["--lang", "pt_BR"]),
    ("free-format", ["--free-format"]),
    ("pgfplotcompat", ["--pgfplotcompat", "1.5"]),
    ("cache", ["-c"]),
    ("force", ["-f"]),
]
for opt, extra in OPTIONS:
    CASES.append((f"raw+{opt}", ["--raw", *AB, *extra]))
    CASES.append((f"tikz+{opt}", ["--tikz", "--tex", *AB, *extra, "-o", "out"]))
# Every test sample against alpha.table, to catch parser changes.
for sample in sorted((REPO / "tests").glob("*.sample")):
    CASES.append((f"sample-{sample.stem}", ["--raw", "alpha.table", sample.name]))
CASES.append(("samples-2-vs-6-col", ["--raw", "2-col.sample", "6-col.sample"]))

API_SNIPPET = r"""
import importlib, inspect, json, warnings
warnings.simplefilter("ignore")
out = {}
for mod in ["perprof", "perprof.main", "perprof.parse", "perprof.prof", "perprof.bokeh",
            "perprof.matplotlib", "perprof.tikz", "perprof.profile_data", "perprof.solver_data"]:
    try:
        m = importlib.import_module(mod)
    except Exception as e:
        out[mod] = {"<import error>": f"{type(e).__name__}: {e}"}
        continue
    names = {}
    for name, obj in vars(m).items():
        if name.startswith("_") or inspect.ismodule(obj):
            continue
        if getattr(obj, "__module__", mod) != mod:
            continue  # imported from elsewhere
        try:
            sig = str(inspect.signature(obj)) if callable(obj) else type(obj).__name__
        except (TypeError, ValueError):
            sig = "<no signature>"
        names[name] = sig
        if inspect.isclass(obj):
            for meth, f in vars(obj).items():
                if not meth.startswith("_") or meth == "__init__":
                    try:
                        names[f"{name}.{meth}"] = str(inspect.signature(f))
                    except (TypeError, ValueError):
                        names[f"{name}.{meth}"] = type(f).__name__
    out[mod] = names
print(json.dumps(out))
"""
RUN_SNIPPET = (
    "import sys; sys.argv[0] = 'perprof'; from perprof.main import main; main()"
)


def normalize(text: str, tmp: str, python: str) -> str:
    """Remove paths and noise that differ between runs but not in behavior."""
    text = text.replace(tmp, "<tmp>")
    text = re.sub(r"/\S*?/site-packages/", "<site>/", text)
    text = text.replace(str(REPO), "<repo>")
    return text.replace(str(Path(python).parent.parent), "<env>")


def run_case(python: str, args: list[str]) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        for f in INPUTS:
            shutil.copy(f, tmp)
        before = set(os.listdir(tmp))
        env = {
            **os.environ,
            "LANG": "C.UTF-8",
            "MPLBACKEND": "Agg",
            "PYTHONWARNINGS": "ignore",
            "PYTHONHASHSEED": "0",
        }  # problems live in a set: fix the row order
        proc = subprocess.run(
            [python, "-c", RUN_SNIPPET, *args],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=300,
            env=env,
            check=False,
        )
        files = {}
        for name in sorted(set(os.listdir(tmp)) - before):
            path = Path(tmp, name)
            if path.suffix in TEXT_SUFFIXES:
                files[name] = normalize(path.read_text(errors="replace"), tmp, python)
            elif path.suffix not in {".aux", ".log"}:  # LaTeX by-products
                files[name] = (
                    f"<{path.suffix or 'file'}, {'empty' if path.stat().st_size == 0 else 'non-empty'}>"
                )
        return {
            "exit": proc.returncode,
            "stdout": normalize(proc.stdout, tmp, python),
            "stderr_last": normalize(
                (proc.stderr.strip().splitlines() or [""])[-1], tmp, python
            ),
            "files": files,
        }


def snapshot(python: str, out: str) -> None:
    # cwd outside the repo, or `import perprof` picks up the checkout instead of the install.
    with tempfile.TemporaryDirectory() as tmp:
        api = subprocess.run(
            [python, "-c", API_SNIPPET],
            capture_output=True,
            text=True,
            check=True,
            cwd=tmp,
        )
    result = {"api": json.loads(api.stdout), "cases": {}}
    for name, args in CASES:
        print(name, file=sys.stderr)
        result["cases"][name] = {"args": args, **run_case(python, args)}
    Path(out).write_text(json.dumps(result, indent=1))


def compare(old_path: str, new_path: str) -> int:
    old, new = (
        json.loads(Path(old_path).read_text()),
        json.loads(Path(new_path).read_text()),
    )
    lines = [
        "# Compatibility report",
        "",
        f"Old: `{old_path}`, new: `{new_path}`",
        "",
        "## Public API",
        "",
    ]
    n_api = 0
    for mod in sorted(set(old["api"]) | set(new["api"])):
        o, n = old["api"].get(mod, {}), new["api"].get(mod, {})
        for name in sorted(set(o) | set(n)):
            if o.get(name) != n.get(name):
                n_api += 1
                if name not in n:
                    lines.append(f"- REMOVED `{mod}.{name}{o[name]}`")
                elif name not in o:
                    lines.append(f"- added `{mod}.{name}{n[name]}`")
                else:
                    lines.append(
                        f"- CHANGED `{mod}.{name}`: `{o[name]}` -> `{n[name]}`"
                    )
    lines += ["", "## CLI cases", ""]
    n_cli = 0
    for name in old["cases"]:
        o, n = old["cases"][name], new["cases"].get(name)
        if n is None:
            continue
        diffs = [k for k in ("exit", "stdout", "stderr_last", "files") if o[k] != n[k]]
        if not diffs:
            continue
        n_cli += 1
        lines.append(f"### `{name}`: `perprof {' '.join(o['args'])}`")
        lines.append("")
        for k in diffs:
            if k == "files" and set(o["files"]) == set(n["files"]):
                changed = [f for f in o["files"] if o["files"][f] != n["files"][f]]
                lines.append(f"- files with different content: {changed}")
                for f in changed:
                    lines += _text_diff(o["files"][f], n["files"][f], f)
            elif k == "stdout":
                lines += _text_diff(o["stdout"], n["stdout"], "stdout")
            else:
                lines.append(f"- {k}: `{_short(o[k])}` -> `{_short(n[k])}`")
        lines.append("")
    same = len(old["cases"]) - n_cli
    lines.insert(
        4,
        f"{n_api} API differences; {n_cli} of {len(old['cases'])} CLI cases differ, {same} identical.\n",
    )
    print("\n".join(lines))
    return 1 if n_api or n_cli else 0


def _short(value) -> str:
    text = json.dumps(value) if not isinstance(value, str) else value
    return text if len(text) < 200 else text[:200] + "..."


def _text_diff(a: str, b: str, label: str) -> list[str]:
    import difflib

    diff = list(
        difflib.unified_diff(
            a.splitlines(), b.splitlines(), "old", "new", lineterm="", n=1
        )
    )
    shown = diff[:40] + (
        [f"... {len(diff) - 40} more diff lines"] if len(diff) > 40 else []
    )
    return [f"- {label} differs:", "", "```diff", *shown, "```"]


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "snapshot":
        snapshot(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] == "compare":
        sys.exit(compare(sys.argv[2], sys.argv[3]))
    else:
        sys.exit(__doc__)
