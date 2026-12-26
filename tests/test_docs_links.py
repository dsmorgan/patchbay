"""Links into the docs: a moved or renamed heading must not leave one behind.

Offline. Checks relative links in the Markdown files, the links to main's files
that the code and the stack files carry, and the anchors that released images
link to."""

import posixpath
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

# Released images link to main's docs, so these stay: as a section, or as a
# heading with one line that links to the new place. Never remove one. A test
# fails when src/ links to an anchor that is not here.
REQUIRED = {
    "docs/deployment.md": (
        "back-up-and-restore", "container-user-and-upgrading",
        "keep-monitoring-through-a-dns-outage", "quick-start", "restore",
        "restore-on-a-new-host-from-the-setup-page",
        # the starter plugin, which people copy
        "install-a-plugin",
    ),
    "docs/configuration.md": (
        "config-history", "devices", "librenms-discard-rates",
        "opnsense-api-user-privileges", "pfsense-rest-api-package",
        "poll-interval",
        "scheduled-backups", "sign-in-lifetime", "snapshot-retention",
        "snapshots", "ssh-host-keys", "statistics-backend", "the-settings-file",
        "update-check",
    ),
    "docs/podman.md": ("upgrade", "install-a-plugin"),
    "docs/collectors.md": (  # the starter plugin
        "declare-your-settings", "names-you-cant-use",
        "what-kind-of-source-it-is", "writing-into-the-model",
    ),
}

# Released changelog sections are frozen, and what these linked to is gone since.
CHANGELOG_GONE = {
    "docs/migration.md",
    "docs/deployment.md#7-verify-snapshot-delivery",
    "docs/deployment.md#8-notifications",
}

SOURCE_DIRS = ("src/", "examples/", "scripts/", "quadlet/", "images/", "stack/")
SOURCE_FILES = ("compose.yaml", "compose.app.yaml", "docker-entrypoint.sh",
                ".env.example")

FENCE = re.compile(r"[ \t>]*(`{3,}|~{3,})(.*)")
CODE_SPAN = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
LINKS = re.compile(
    r"""\]\(\s*<?([^)\s>]+)>?(?:\s+["'][^)]*)?\)"""   # [text](target "title")
    r"""|^ {0,3}\[[^\]^]+\]:\s+<?([^\s>]+)"""         # [ref]: target
    r"""|<(?:a|img)\s[^>]*?(?:href|src)="([^"]+)\"""")  # raw HTML
MAIN = "github.com/dsmorgan/patchbay/blob/main/"
MAIN_LINK = re.compile(re.escape(MAIN) + r"([\w./-]*)(#[\w-]+|\{\{[^}]*\}\}|[#{$])?")
# `{% set docs = "…/blob/main/X" %}`, then `{{ docs }}#anchor`
SET_BASE = re.compile(r'{%-?\s*set\s+(\w+)\s*=\s*"https://' + re.escape(MAIN) + r'([\w./-]+)"')
USE_BASE = re.compile(r"{{\s*(\w+)\s*}}#([\w-]+)")
SETTING_DOCS = re.compile(r"""\bdocs=(["'])(.+?)\1""")  # "More in the docs"
BARE = re.compile(r"(?<![\w/])(docs/[\w./-]+\.md#[\w-]+)")  # in a comment or message


def prose(text):
    """(number, line) for each line that is not fenced code or a comment."""
    text = re.sub(r"<!--.*?-->", lambda m: "\n" * m[0].count("\n"), text,
                  flags=re.S)
    fence = None
    for number, line in enumerate(text.split("\n"), 1):
        m = FENCE.match(line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = None
        elif m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
        else:
            yield number, line


def slug(heading):
    """GitHub's anchor for a heading, before it numbers the duplicates."""
    parts = CODE_SPAN.split(heading)  # [text, ticks, code, text, ...]
    for i in range(0, len(parts), 3):
        t = re.sub(r"!?\[([^\]]*)\](\([^)]*\)|\[[^\]]*\])", r"\1", parts[i])
        t = re.sub(r"<[^>]*>", "", t)
        parts[i] = re.sub(r"(?<!\w)_+(.+?)_+(?!\w)", r"\1", t)
    text = "".join(p for i, p in enumerate(parts) if i % 3 != 1)
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def anchors(text):
    found = set()
    for _, line in prose(text):
        m = re.match(r" {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?\s*$", line)
        if m:
            base = name = slug(m[1])
            n = 0
            while name in found:
                n += 1
                name = f"{base}-{n}"
            found.add(name)
        found.update(re.findall(r'<a\s+(?:name|id)="([^"]+)"', line))
    return found


def wrong(repo, path, anchor):
    """Why `path#anchor` does not resolve in `repo` ({path: text}), or None."""
    if path not in repo and not any(p.startswith(path + "/") for p in repo):
        return "no such file" if path else None
    if anchor and path.endswith(".md") and anchor not in anchors(repo[path]):
        return "no such heading"
    return None


def links(repo, name):
    """(line, target as written, path, anchor) for each link into the repo."""
    text = repo[name]
    if name.endswith(".md"):
        for number, line in prose(text):
            for m in LINKS.finditer(CODE_SPAN.sub("code", line)):
                target = m[1] or m[2] or m[3]
                if MAIN in target:
                    path, _, anchor = target.split(MAIN)[1].partition("#")
                elif re.match(r"[a-z][a-z0-9+.-]*:|//", target):
                    continue
                else:
                    path, _, anchor = target.partition("#")
                    path = posixpath.normpath(posixpath.join(
                        posixpath.dirname(name), path)) if path else name
                yield number, target, path.rstrip("/"), anchor
        return
    yield from app_links(repo, name)
    for number, line in enumerate(text.split("\n"), 1):
        for m in BARE.finditer(line):  # a mention in a comment or a message
            path, _, anchor = m[1].partition("#")
            yield number, m[0], path, anchor


def app_links(repo, name):
    """The same, for the links that code builds or carries."""
    bases = {m[1]: m[2] for t in repo.values() for m in SET_BASE.finditer(t or "")}
    for number, line in enumerate(repo[name].split("\n"), 1):
        for m in MAIN_LINK.finditer(line):
            path, rest = m[1].rstrip("./"), m[2] or ""
            if rest.startswith("#") and len(rest) > 1:
                yield number, m[0], path, rest[1:]
            elif rest and "v.single.docs" not in rest:  # SETTING_DOCS has those
                yield number, m[0], "(a link built in a way this test can't read)", ""
            else:
                yield number, m[0], path, ""
        for m in USE_BASE.finditer(line):
            if m[1] in bases:  # not a link to a page of the app
                yield number, m[0], bases[m[1]], m[2]
        for m in SETTING_DOCS.finditer(line):
            path, _, anchor = m[2].partition("#")
            yield number, m[0], "docs/" + path, anchor


def scanned(name):
    return name.endswith(".md") or (
        (name.startswith(SOURCE_DIRS) or name in SOURCE_FILES)
        and not name.startswith("src/patchbay/static/"))


def broken(repo):
    """(file, line, target, reason) for each link that does not resolve."""
    return [(name, number, target, why)
            for name in sorted(repo) if scanned(name)
            for number, target, path, anchor in links(repo, name)
            if (why := wrong(repo, path, anchor))]


def missing(repo, required):
    return [f"{path}#{a}: {why}" for path, names in required.items()
            for a in names if (why := wrong(repo, path, a))]


def unlisted(repo, required):
    """The anchors that src/ links to and `required` does not have."""
    return [f"{name}:{number}: {path}#{anchor}"
            for name in sorted(repo)
            if name.startswith("src/") and scanned(name) and not name.endswith(".md")
            for number, _, path, anchor in app_links(repo, name)
            if anchor and anchor not in required.get(path, ())]


@pytest.fixture(scope="module")
def repo():
    """The files git tracks: {path: text, or "" if not scanned}."""
    try:
        r = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                           capture_output=True, text=True)
    except FileNotFoundError:
        pytest.skip("git is not installed, and these tests read its file list")
    names = r.stdout.split("\0")
    if r.returncode or "CHANGELOG.md" not in names:
        pytest.skip("not a git checkout, and these tests read git's file list")
    out = {}
    for name in names:
        if name and (ROOT / name).is_file():
            out[name] = ((ROOT / name).read_text(encoding="utf-8", errors="replace")
                         if scanned(name) else "")
    return out


def test_links_resolve(repo):
    released = next(n for n, line in prose(repo["CHANGELOG.md"])
                    if re.match(r"## \[?\d", line))
    bad, used = [], set()
    for name, number, target, why in broken(repo):
        if name == "CHANGELOG.md" and number > released \
                and target in CHANGELOG_GONE:
            used.add(target)
        else:
            bad.append(f"{name}:{number}: {target}: {why}")
    assert not bad, "\n".join(bad)
    assert used == CHANGELOG_GONE, "remove from CHANGELOG_GONE, no longer needed"


def test_anchors_that_released_images_link_to(repo):
    gone = missing(repo, REQUIRED)
    assert not gone, "released images link to these:\n" + "\n".join(gone)


def test_every_app_anchor_is_required(repo):
    new = unlisted(repo, REQUIRED)
    assert not new, ("add these to REQUIRED in this file: released images read "
                     "main's docs, so the anchor has to stay once a release "
                     "links to it\n" + "\n".join(new))


def test_the_app_links_are_found(repo):
    """Each way the app builds a link is still one this test reads."""
    found = {f"{path}#{a}" for name in repo if scanned(name)
             for _, _, path, a in links(repo, name)}
    for link in ("docs/configuration.md#devices",      # written out
                 "docs/deployment.md#restore",         # {{ docs }}#...
                 "docs/configuration.md#poll-interval",  # docs="..."
                 "docs/podman.md#upgrade"):            # a constant
        assert link in found


def test_a_broken_link_or_anchor_is_caught():
    guide = ("# A `code_name` & [a link](../README.md), _again_\n## Twice\n## Twice\n"
             "  ```\n  # not a heading\n  [no](gone.md)\n  ```\n")
    repo = {
        "docs/guide.md": guide,
        "README.md": "[a](docs/guide.md#a-code_name--a-link-again)\n"
                     "[b](docs/guide.md#twice-1) `[c](no.md)` [d](docs)\n"
                     "[e](docs/gone.md)\n[f](docs/guide.md#not-a-heading)\n",
        "src/a.html": f'{{% set docs = "https://{MAIN}docs/guide.md" %}}\n'
                      '<a href="{{ docs }}#gone">\n'
                      f"see https://{MAIN}docs/guide.md#twice.\n"
                      f"https://{MAIN}docs/guide.md#{{anchor}}\n",
        "src/b.py": 'Value(docs="guide.md#nope")\n# docs/guide.md#twice-2\n',
    }
    assert [(f, n) for f, n, _, _ in broken(repo)] == [
        ("README.md", 3), ("README.md", 4), ("src/a.html", 2),
        ("src/a.html", 4), ("src/b.py", 1), ("src/b.py", 2)]


def test_an_app_anchor_that_is_not_required_is_caught():
    repo = {"src/a.py": f'U = "https://{MAIN}docs/g.md#one"\n'
                        "Value(docs='g.md#two')\n# docs/g.md#mentioned\n",
            "src/a.html": f'{{% set d = "https://{MAIN}docs/g.md" %}}{{{{ d }}}}#three\n',
            "scripts/a.sh": f"# https://{MAIN}docs/g.md#script\n"}
    assert unlisted(repo, {}) == [
        "src/a.html:1: docs/g.md#three", "src/a.py:1: docs/g.md#one",
        "src/a.py:2: docs/g.md#two"]


def test_a_removed_required_anchor_is_caught():
    repo = {"docs/guide.md": "## Restore\n"}
    assert missing(repo, {"docs/guide.md": ("restore",)}) == []
    assert missing(repo, {"docs/guide.md": ("upgrade",), "docs/x.md": ("a",)}) == [
        "docs/guide.md#upgrade: no such heading", "docs/x.md#a: no such file"]
