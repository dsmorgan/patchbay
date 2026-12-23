"""Links into the docs: a moved or renamed heading must not leave one behind,
and no page grows too long (#776).

Offline. Checks relative links in the Markdown files, the links to main's files
that the code and the stack files carry, and the anchors that released images
link to, and the sections that a message names."""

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
    # OLD: only these two files' headings are left, for 0.52.0 and earlier
    "docs/deployment.md": (
        "back-up-and-restore", "container-user-and-upgrading",
        "keep-monitoring-through-a-dns-outage", "quick-start", "restore",
        "restore-on-a-new-host-from-the-setup-page",
        # the starter plugin, which people copy
        "install-a-plugin",
        # ADR-0006, and what .env.example, the config backup engine's log, and
        # Ops tell people to look up
        "what-the-engines-share-with-patchbay", "patchbays-env-file-dataenv",
        "write-oxidizeds-files-by-hand", "upgrade",
    ),
    "docs/configuration.md": (
        "config-history", "devices", "librenms-discard-rates",
        "opnsense-api-user-privileges", "pfsense-rest-api-package",
        "poll-interval",
        "scheduled-backups", "sign-in-lifetime", "snapshot-retention",
        "snapshots", "ssh-host-keys", "the-settings-file", "update-check",
        "rename-a-device",      # an import's error names it
    ),
    "docs/backup.md": ("change-the-daily-backup", "move-to-a-new-host"),
    "docs/config-backup.md": ("config-history", "ssh-host-keys"),
    "docs/dns-outage.md": ("pin-modes",),
    "docs/install.md": ("install-with-docker-compose",),
    "docs/opnsense.md": ("dhcp-leases", "privileges"),
    "docs/pfsense.md": ("before-you-start",),
    "docs/plugins.md": ("install-it",),     # the starter plugin
    "docs/settings.md": (
        "choose-how-often-patchbay-polls", "other-polling-options",
        "statistics-backend",
    ),
    "docs/sign-in.md": ("set-how-long-a-sign-in-lasts",),
    "docs/snapshots.md": (
        "copy-snapshots-off-the-host", "retention", "take-a-snapshot",
        "take-a-snapshot-on-a-critical-alert",
    ),
    "docs/upgrade.md": ("know-when-a-new-release-is-out", "upgrade-patchbay"),
    "docs/podman.md": ("upgrade", "install-a-plugin"),
    "docs/collectors.md": (  # the starter plugin
        "declare-your-settings", "names-you-cant-use",
        "what-kind-of-source-it-is", "writing-into-the-model",
    ),
}

# The guides that the short pages replaced: a list of links, and nothing new
# links to them.
OLD = ("docs/configuration.md", "docs/deployment.md")
MAX_WORDS = 1800        # a page, as `wc -w` counts
LONG = {
    "docs/changelog-archive.md": "the notes of old releases, which don't change",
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
# "Heading" in docs/page.md, or docs/page.md ("Heading"), in a comment or message
NAMED = re.compile(r'''\\?"([^"\\]+)\\?"\s+in\s+(docs/[\w./-]+\.md)'''
                   r'''|(docs/[\w./-]+\.md)\s+\("([^"]+)"\)''')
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


def named(text):
    """(path, heading) for each section that a comment or a message names,
    also over a line break in a comment."""
    for m in NAMED.finditer(re.sub(r"\n[ \t]*#?[ \t]*", " ", text)):
        yield (m[2], m[1]) if m[2] else (m[3], m[4])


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
    """docs/changelog-archive.md links to the docs at each release's own tag, so
    a later move breaks nothing there."""
    bad = [f"{name}:{number}: {target}: {why}"
           for name, number, target, why in broken(repo)]
    assert not bad, "\n".join(bad)


def test_anchors_that_released_images_link_to(repo):
    gone = missing(repo, REQUIRED)
    assert not gone, "released images link to these:\n" + "\n".join(gone)


def test_every_app_anchor_is_required(repo):
    new = unlisted(repo, REQUIRED)
    assert not new, ("add these to REQUIRED in this file: released images read "
                     "main's docs, so the anchor has to stay once a release "
                     "links to it\n" + "\n".join(new))


def test_a_section_that_a_message_names_exists(repo):
    sections = [(name, path, heading) for name in sorted(repo)
                if scanned(name) and not name.endswith(".md")
                for path, heading in named(repo[name])]
    assert {"src/patchbay/settings_store.py", "src/patchbay/data_modes.py", "docker-entrypoint.sh",
            "images/monitor/setup.sh"} <= {name for name, _, _ in sections}
    bad = [f'{name}: "{heading}" in {path}: {why}' for name, path, heading in sections
           if (why := wrong(repo, path, slug(heading)))]
    assert not bad, "\n".join(bad)


def test_nothing_new_links_to_the_old_guides(repo):
    """The changelog, the ADRs, and the archive are records, and keep theirs."""
    bad = [f"{name}:{number}: {target}: link to the page that has it now"
           for name in sorted(repo) if scanned(name)
           and not name.startswith(("CHANGELOG", "docs/adr/", "docs/changelog-archive"))
           for number, target, path, _ in links(repo, name) if path in OLD]
    bad += [f"{name}:{number}: {path}: name the page that has it now"     # without a link
            for name in sorted(repo) if name.startswith(SOURCE_DIRS) or name in SOURCE_FILES
            for number, line in enumerate(repo[name].split("\n"), 1)
            for path in OLD if path in line]
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("path", OLD)
def test_the_old_guides_are_only_links(repo, path):
    """Each heading that a release links to, with the way to its new place."""
    intro, *sections = re.split(r"^## ", repo[path], flags=re.M)
    assert {slug(s.split("\n")[0]) for s in sections} == set(REQUIRED[path])
    for s in sections:
        text = s.split("\n", 1)[1]
        assert LINKS.search(text) and len(text.split()) < 40, s


def test_no_user_page_is_too_long(repo):
    """A page answers one question. Split a longer one, or shorten it (#776)."""
    long = {name: n for name in repo if re.fullmatch(r"docs/[^/]+\.md", name)
            and name not in LONG and (n := len(repo[name].split())) > MAX_WORDS}
    assert not long, f"longer than {MAX_WORDS} words: {long}"


def test_the_index_has_every_user_page(repo):
    index = {path for _, _, path, _ in links(repo, "docs/README.md")}
    pages = {name for name in repo if re.fullmatch(r"docs/[^/]+\.md", name)}
    assert not pages - index - {"docs/README.md", *OLD}


def test_the_app_links_are_found(repo):
    """Each way the app builds a link is still one this test reads."""
    found = {f"{path}#{a}" for name in repo if scanned(name)
             for _, _, path, a in links(repo, name)}
    for link in ("docs/config-backup.md#ssh-host-keys",  # written out
                 "docs/backup.md#move-to-a-new-host",    # {{ docs }}#...
                 "docs/settings.md#choose-how-often-patchbay-polls",  # docs="..."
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


def test_a_named_section_is_read():
    text = ('print("see \\"Fix it\\" in docs/a.md")\n'
            '# the formats are in docs/b.md ("Request and\n#   state files").\n'
            'See "Run it" in docs/c.md.\n')
    assert list(named(text)) == [("docs/a.md", "Fix it"), ("docs/b.md", "Request and state files"),
                                 ("docs/c.md", "Run it")]
