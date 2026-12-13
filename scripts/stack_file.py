"""Generate the stack files from their one template (#337).

    python scripts/stack_file.py           # write compose.yaml and compose.app.yaml
    python scripts/stack_file.py --check   # exit 1 if either is out of date

stack/compose.template.yaml holds both files. A block between `#@ full` and
`#@ end` is only in compose.yaml (patchbay and its engines); one between
`#@ app` and `#@ end` is only in compose.app.yaml (the two patchbay services).
The marker lines themselves appear in neither. Three placeholders are filled:

- `@REVISION@`: the stack revision, `patchbay.stack.REVISION`
- `@TAG@`: the default image tag: `latest` before 1.0, then the major tag
  (`1`), which the image build publishes from 1.0.0 (ADR-0006)
- nothing else: an `@WORD@` left over is an error

Run it with the checkout's code on the path, as CI does:
`PYTHONPATH=src python scripts/stack_file.py`. The release workflow attaches
the two outputs to each release, after the same --check.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from patchbay import __version__  # noqa: E402
from patchbay.stack import REVISION  # noqa: E402

TEMPLATE = ROOT / "stack" / "compose.template.yaml"
OUTPUTS = {"full": ROOT / "compose.yaml", "app": ROOT / "compose.app.yaml"}
_MARKER = re.compile(r"^\s*#@\s*(\w+)\s*$")
_LEFTOVER = re.compile(r"@[A-Z_]+@")


def default_tag(version: str) -> str:
    """The tag the files name when .env sets none. Major zero has no major
    tag, so before 1.0 it is `latest`."""
    major = int(version.split(".")[0])
    return "latest" if major == 0 else str(major)


def render(variant: str, template: str, version: str = __version__,
           revision: int = REVISION) -> str:
    """One stack file from the template's text."""
    if variant not in OUTPUTS:
        raise ValueError(f"unknown variant {variant!r}")
    out: list[str] = []
    block: str | None = None
    for n, line in enumerate(template.splitlines(keepends=True), 1):
        m = _MARKER.match(line)
        if m:
            word = m.group(1)
            if word == "end":
                if block is None:
                    raise ValueError(f"line {n}: #@ end without a block")
                block = None
            elif word in OUTPUTS:
                if block is not None:
                    raise ValueError(f"line {n}: #@ {word} inside a #@ {block} block")
                block = word
            else:
                raise ValueError(f"line {n}: unknown marker #@ {word}")
            continue
        if block is None or block == variant:
            out.append(line)
    if block is not None:
        raise ValueError(f"the #@ {block} block has no #@ end")
    text = ("".join(out).replace("@REVISION@", str(revision))
            .replace("@TAG@", default_tag(version)))
    left = _LEFTOVER.search(text)
    if left:
        raise ValueError(f"unknown placeholder {left.group(0)}")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="change nothing; exit 1 if a file is out of date")
    args = parser.parse_args(argv)
    template = TEMPLATE.read_text(encoding="utf-8")
    stale = []
    for variant, path in OUTPUTS.items():
        text = render(variant, template)
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        if args.check:
            stale.append(path.name)
        else:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.name}")
    if stale:
        print(f"out of date: {', '.join(stale)}. Run: PYTHONPATH=src python "
              f"scripts/stack_file.py, and commit the result.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
