"""Проверка локальных markdown-ссылок и якорей без сети.

Внешние ссылки (http/https/mailto) не проверяются. Локальные файлы должны
существовать, а якорь — совпадать с заголовком целевого файла (или с явным
HTML-якорем). Код в блоках ``` и инлайн-коде не разбирается.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

from variants.base import REPO_ROOT

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ANCHOR_RE = re.compile(r"<a\s+(?:name|id)=\"([^\"]+)\"", re.IGNORECASE)
CODE_FENCE_RE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE_RE = re.compile(r"`[^`]*`")


def github_slug(heading: str) -> str:
    """Якорь GitHub для заголовка: нижний регистр, без пунктуации, пробелы -> '-'."""

    text = heading.strip().lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", "-", text)


def iter_markdown(*roots: Path) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if root.is_file():
            files.append(root)
        else:
            files.extend(sorted(root.rglob("*.md")))
    return files


def extract_links(text: str) -> list[str]:
    links: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if CODE_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        cleaned = INLINE_CODE_RE.sub("", line)
        links.extend(LINK_RE.findall(cleaned))
    return links


def anchors_in(text: str) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in text.splitlines():
        if CODE_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.match(line)
        if match:
            base = github_slug(match.group(2))
            count = counts.get(base, 0)
            counts[base] = count + 1
            anchors.add(base if count == 0 else f"{base}-{count}")
        anchors.update(HTML_ANCHOR_RE.findall(line))
    return anchors


def check_file(path: Path, cache: dict[Path, set[str]]) -> list[str]:
    errors: list[str] = []
    text = path.read_text(encoding="utf-8")
    for raw in extract_links(text):
        target = unquote(raw)
        if target.startswith(("#", "http://", "https://", "mailto:")):
            if target.startswith("#"):
                target_path = path
                anchor = target[1:]
            else:
                continue
        else:
            file_part, _, anchor = target.partition("#")
            target_path = (path.parent / file_part).resolve()
            if not target_path.exists():
                errors.append(f"{path}: ссылка ведёт на несуществующий файл {raw}")
                continue
            if target_path.is_dir():
                continue
        if not anchor or target_path.suffix.lower() != ".md":
            continue
        if target_path not in cache:
            cache[target_path] = anchors_in(target_path.read_text(encoding="utf-8"))
        if anchor not in cache[target_path]:
            errors.append(f"{path}: якорь #{anchor} не найден в {target_path}")
    return errors


def check_markdown_links(roots: list[Path] | None = None) -> list[str]:
    root = REPO_ROOT
    if roots is None:
        roots = [root / "README.md", root / "docs", root / "e2e", root / "chaos"]
    cache: dict[Path, set[str]] = {}
    errors: list[str] = []
    for path in iter_markdown(*roots):
        errors.extend(check_file(path, cache))
    return errors


def main() -> int:
    errors = check_markdown_links()
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"битых локальных ссылок и якорей: {len(errors)}", file=sys.stderr)
        return 1
    print("локальные markdown-ссылки и якоря в порядке")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
