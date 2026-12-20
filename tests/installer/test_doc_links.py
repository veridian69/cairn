"""Every relative link in an exported Markdown document resolves: its file
exists and its ``#fragment`` names a heading or an explicit anchor there.

Where the export policy is present, the documents are the Markdown files it
exports and its overlays, each read at the path it is published at; in an
exported tree, every Markdown file."""

import json
import re
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

import pytest
from markdown_it import MarkdownIt

ROOT = Path(__file__).parents[2]
OVERLAY = ROOT / "public-release" / "overlay"


def _policy() -> dict | None:  # type: ignore[type-arg]
    """The export policy: the one JSON document beside the overlays with
    ``files`` and ``overlays``; absent from an exported tree."""
    for path in sorted(OVERLAY.parent.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and {"files", "overlays"} <= document.keys():
            return document
    return None


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)[ \t#]*$")
_ANCHOR = re.compile(r"""<a\s[^>]*?(?:id|name)\s*=\s*["']([^"']+)["']""")


def _exported() -> dict[str, Path]:
    """Published path -> the file whose text is published there."""
    policy = _policy()
    if policy is None:
        # The published tree is what Git tracks. `make check` fills ignored
        # caches (garden/.cache holds the Go module cache) with third-party
        # Markdown whose links are not ours to check.
        if (ROOT / ".git").exists():
            listed = subprocess.run(
                ["git", "-C", str(ROOT), "ls-files", "-z", "--", "*.md"],
                check=True,
                capture_output=True,
            ).stdout.decode()
            return {name: ROOT / name for name in listed.split("\0") if name}
        skipped = {".venv", "node_modules", ".git", ".cache"}
        return {
            path.relative_to(ROOT).as_posix(): path
            for path in ROOT.rglob("*.md")
            if not skipped & set(path.parts)
        }
    documents = {name: ROOT / name for name in policy["files"] if name.endswith(".md")}
    documents.update(
        {name: OVERLAY / name for name in policy["overlays"] if name.endswith(".md")}
    )
    return documents


def _published() -> set[str] | None:
    """Every published path and directory, or None in an exported tree,
    where the file system is what was published."""
    policy = _policy()
    if policy is None:
        return None
    files = set(policy["files"]) | set(policy["overlays"]) | set(policy["binary"])
    directories = {
        parent.as_posix()
        for name in files
        for parent in PurePosixPath(name).parents
        if parent.as_posix() != "."
    }
    # The repository root, as a link to it resolves: the empty path.
    return files | directories | {""}


def _slug(heading: str) -> str:
    """GitHub's heading anchor: inline markup and punctuation dropped,
    lower case, spaces to hyphens."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "").replace("*", "")
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def _anchors(text: str) -> set[str]:
    anchors: set[str] = set(_ANCHOR.findall(text))
    seen: dict[str, int] = {}
    fence = None
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if marker:
            if fence is None:
                fence = marker.group(1)[0]
            elif marker.group(1)[0] == fence:
                fence = None
            continue
        heading = _HEADING.match(line) if fence is None else None
        if heading:
            slug = _slug(heading.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _destinations(text: str) -> list[str]:
    found: list[str] = []

    def walk(tokens: list) -> None:  # type: ignore[type-arg]
        for token in tokens:
            if token.type == "link_open":
                href = token.attrGet("href")
                if isinstance(href, str):
                    found.append(href)
            walk(token.children or [])

    walk(MarkdownIt("commonmark").enable(["table"]).parse(text))
    return found


def _dangling() -> list[str]:
    documents = _exported()
    texts = {name: path.read_text(encoding="utf-8") for name, path in documents.items()}
    return _problems(texts, _published())


def _problems(texts: dict[str, str], published: set[str] | None) -> list[str]:
    """Each relative link in ``texts`` (published path -> text) whose file
    is not published, or whose fragment names no anchor there."""
    problems = []
    for name, text in sorted(texts.items()):
        for destination in _destinations(text):
            parts = urlsplit(destination)
            if parts.scheme or parts.netloc or destination.startswith("mailto:"):
                continue
            target = name
            if parts.path:
                joined = PurePosixPath(name).parent / unquote(parts.path)
                resolved: list[str] = []
                above_root = False
                for part in joined.parts:
                    if part == "..":
                        if not resolved:
                            above_root = True
                            break
                        resolved.pop()
                    elif part != ".":
                        resolved.append(part)
                if above_root:
                    problems.append(
                        f"{name}: {destination} (above the repository root)"
                    )
                    continue
                target = "/".join(resolved)
                exists = (
                    (ROOT / target).exists()
                    if published is None
                    else target in texts or target in published
                )
                if not exists:
                    problems.append(f"{name}: {destination} (no such file)")
                    continue
            if parts.fragment and target.endswith(".md"):
                body = texts.get(target)
                if body is None:
                    body = (ROOT / target).read_text(encoding="utf-8")
                if unquote(parts.fragment).lower() not in _anchors(body):
                    problems.append(f"{name}: {destination} (no such anchor)")
    return problems


def test_slugs_follow_github() -> None:
    assert _slug("The `store:` block") == "the-store-block"
    assert _slug("Deprecated: SQLite, Graphiti and FalkorDB") == (
        "deprecated-sqlite-graphiti-and-falkordb"
    )
    assert _slug("Quick Attic write/read test") == "quick-attic-writeread-test"
    assert _anchors("# A\n## A\n```\n# B\n```\n") == {"a", "a-1"}


@pytest.mark.parametrize("problem", _dangling() or ["none"])
def test_exported_documents_have_no_dangling_internal_link(problem: str) -> None:
    assert problem == "none"


@pytest.mark.skipif(_policy() is None, reason="an exported tree has no private file")
def test_a_link_to_an_unpublished_file_is_dangling() -> None:
    """A file that exists here but is not published is no link target."""
    policy = _policy()
    assert policy is not None
    private = next(
        name
        for name in sorted(policy["excluded"])
        if (ROOT / name).is_file() and "/" not in name
    )
    texts = {"docs/example.md": f"[private](../{private})\n"}
    assert _problems(texts, _published()) == [
        f"docs/example.md: ../{private} (no such file)"
    ]
    assert (
        _problems({"docs/example.md": "[readme](../README.md)\n"}, _published()) == []
    )


def test_a_link_to_the_repository_root_resolves() -> None:
    """``../`` from docs/ names the published root, in either tree."""
    texts = {"docs/example.md": "[root](../)\n[root again](..)\n"}
    assert _problems(texts, _published()) == []


def test_a_link_above_the_repository_root_is_dangling() -> None:
    """Climbing past the root names nothing published, even though the
    root itself, the empty path, is a published target."""
    texts = {
        "docs/example.md": "[gone](../../missing-file-987.md)\n[up](../..)\n",
        "README.md": "[up](../README.md)\n",
    }
    assert _problems(texts, _published()) == [
        "README.md: ../README.md (above the repository root)",
        "docs/example.md: ../../missing-file-987.md (above the repository root)",
        "docs/example.md: ../.. (above the repository root)",
    ]
