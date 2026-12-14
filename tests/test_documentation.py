"""Offline checks for the GitHub Markdown shipped with this checkout."""

import ast
import json
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import regex
import yaml
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
TARGETS = dict(re.findall(r"^([\w.-]+):[ \t]*(.*?)$", MAKEFILE, re.MULTILINE))


@pytest.fixture(scope="module")
def pages():
    # Never traverse ignored worktrees, .env files or local incident attachments.
    files = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=ROOT)
    parser = MarkdownIt("commonmark").enable("table")
    return {
        path: parser.parse((ROOT / path).read_text(encoding="utf-8"))
        for path in files.decode().split("\0") if path
    }


def heading_ids(tokens):
    """Map local GitHub-style heading IDs to their section starts."""
    seen = {}
    for i, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        parts = tokens[i + 1].children
        title = "".join(t.content for t in parts if t.type in {"text", "code_inline"})
        slug = regex.sub(r"[^\p{L}\p{N}\p{M} _-]", "", title.strip().lower()).replace(" ", "-")
        anchor, suffix = slug, 0
        while anchor in seen:
            suffix += 1
            anchor = f"{slug}-{suffix}"
        seen[anchor] = i
    return seen


def test_local_links_and_navigation(pages):
    anchors = {p: heading_ids(tokens) for p, tokens in pages.items()}
    links = {p: set() for p in pages}
    tracked = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0"))
    directories = {str(parent) for p in tracked for parent in Path(p).parents}
    errors = []
    for path, tokens in pages.items():
        for token in tokens:
            for child in token.children or []:
                if child.type not in {"link_open", "image"}:
                    continue
                href = child.attrGet("href" if child.type == "link_open" else "src")
                url = urlsplit(href)
                if url.scheme or url.netloc:
                    continue
                target = path if not url.path else posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), unquote(url.path))
                )
                if target in directories and f"{target}/README.md" in pages:
                    target += "/README.md"
                if (target not in tracked and target not in directories) or (
                    url.fragment and unquote(url.fragment) not in anchors.get(target, set())
                ):
                    errors.append(f"{path}:{token.map[0] + 1}: {href}")
                if target in pages and child.type == "link_open":
                    links[path].add(target)
    assert not errors, "\n".join(errors)

    reached = {"README.md"}
    frontier = reached
    while frontier:
        frontier = set().union(*(links[p] for p in frontier)) - reached
        reached.update(frontier)
    assert not pages.keys() - reached, sorted(pages.keys() - reached)
    direct = links["README.md"]
    two_steps = direct.union(*(links[p] for p in direct))
    assert {"docs/clients/README.md", "docs/deployment.md", "docs/upgrades/README.md",
            "docs/troubleshooting.md", "docs/two-node.md", "docs/admin-access.md"} <= two_steps


@pytest.mark.parametrize(("page", "anchor", "destination"), [
    ("deployment", "подключение-b-к-работающему-production", "two-node.md"),
    ("deployment", "возврат-к-одному-узлу", "two-node.md"),
    ("deployment", "миграция-postgresql-litellm", "upgrades/litellm.md"),
    ("deployment", "обновление-с-v072-redis-mapping-v4", "upgrades/history.md"),
    ("deployment", "обновление-с-v062-до-v070", "upgrades/history.md"),
    ("deployment", "откат-версии-на-v062", "upgrades/history.md"),
    ("deployment", "переход-production-с-v050-на-v060", "upgrades/history.md"),
    ("monitoring", "доступ-к-monitor-и-logs", "admin-access.md"),
    ("monitoring", "разбор-всплеска-и-http-503", "troubleshooting.md"),
    ("monitoring", "обновление-litellm", "upgrades/litellm.md"),
    ("architecture", "объединение-результатов", "protection/recognition.md"),
])
def test_saved_bookmarks_point_to_current_procedures(pages, page, anchor, destination):
    # Old URLs can have no remaining inbound link in the current checkout.
    tokens = pages[f"docs/{page}.md"]
    start = heading_ids(tokens)[anchor]
    for token in tokens[start + 1:]:
        if token.type == "heading_open":
            break
        for child in token.children or []:
            if child.type == "link_open" and urlsplit(child.attrGet("href")).path == destination:
                return
    pytest.fail(f"{page}#{anchor} no longer points to {destination}")


def check_make_examples(source):
    """Check the simple make commands we publish, without expanding shell expressions."""
    exported = False
    for line in source.replace("\\\n", " ").splitlines():
        if re.match(r"^\s*(export STACK=\S+|: .*?\$\{STACK:\?)", line):
            exported = True
        if re.match(r"^\s*unset\b.*\bSTACK\b", line):
            exported = False
        command = re.match(r"^\s*make\s+([\w.-]+)\b(.*)", line)
        if not command:
            continue
        target, args = command.groups()
        assert target in TARGETS, f"Unknown Make target: {target}"
        if "require-stack" in TARGETS[target].split():
            assert exported or re.search(r"\bSTACK=\S+", args), f"Missing STACK: {target}"


def test_fenced_examples_are_syntax_only(pages):
    for path, tokens in pages.items():
        for token in tokens:
            if token.type != "fence" or not token.info:
                continue
            language = token.info.split()[0]
            source = token.content
            try:
                if language in ("bash", "sh"):
                    result = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-n"], env={}, text=True,
                        input=source, capture_output=True, timeout=5,
                    )
                    assert result.returncode == 0, result.stderr
                    if not path.startswith("docs/research/") and path != "docs/upgrades/history.md":
                        check_make_examples(source)
                elif language in ("json", "jsonc"):
                    json.loads(source)
                elif language == "yaml":
                    yaml.safe_load(source)
                elif language == "toml" and sys.version_info >= (3, 11):
                    import tomllib

                    tomllib.loads(source)
                elif language == "python":
                    ast.parse(source)
                elif language in ("env", "dotenv"):
                    for line in source.splitlines():
                        if line.strip() and not line.lstrip().startswith("#"):
                            assert re.match(r"^[A-Z_][A-Z0-9_]*=", line)
            except (AssertionError, SyntaxError, ValueError, yaml.YAMLError, subprocess.TimeoutExpired) as error:
                pytest.fail(f"{path}:{token.map[0] + 1} ({language}): {error}")


def test_make_checks_require_a_stack_in_the_same_example():
    check_make_examples("make build\nmake up STACK=litellm-presidio")
    check_make_examples("export STACK=litellm-presidio\nmake health")
    with pytest.raises(AssertionError, match="Missing STACK"):
        check_make_examples("export STACK=litellm-presidio\nunset STACK\nmake health")
    with pytest.raises(AssertionError, match="Unknown Make target"):
        check_make_examples("make no-such-target")


def test_current_recognition_and_export_contracts():
    rules = (ROOT / "docs/protection/recognition.md").read_text(encoding="utf-8")
    assert "только слитный хвост справа" not in rules
    assert "все неперекрытые части" in " ".join(rules.split())
    assert "ошибка координат" in rules and "документа" in rules
    manifest = json.loads((ROOT / "presidio/model_manifest.json").read_text(encoding="utf-8"))
    for name in ("docs/configuration.md", "docs/ner-triton.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert manifest["model_id"] in text and manifest["revision"] in text
        assert "NER_DYNAMIC_SEQUENCE" in text and "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING" in text
