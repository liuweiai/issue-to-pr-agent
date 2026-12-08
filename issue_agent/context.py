"""Bounded excerpts of a pinned Python file, with the exact line ranges shown."""

import ast
from dataclasses import dataclass

from .core import STOP, search_terms

FILE_CONTEXT_BYTES = 14_000
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Excerpt:
    text: str
    ranges: list[tuple[int, int]]


def function_ranges(content):
    try:
        tree = ast.parse(content)
    except (SyntaxError, RecursionError, ValueError):
        return []
    results = []
    lines = content.split("\n")

    def decorator_start(item):
        # A parenthesized decorator's expression lineno points at the inner line;
        # walk back to the '@' that opens the decorator.
        index = item.lineno - 1
        while index >= 0:
            if lines[index].lstrip().startswith("@"):
                return index + 1
            index -= 1
        return item.lineno

    def scan(node, scope):
        if isinstance(node, (ast.ClassDef, *FUNCTIONS)):
            scope = (*scope, node.name)
        if isinstance(node, FUNCTIONS):
            begin = min((decorator_start(item) for item in node.decorator_list), default=node.lineno)
            results.append((".".join(scope), begin, node.end_lineno))
        for child in ast.iter_child_nodes(node):
            scan(child, scope)

    try:
        scan(tree, ())
    except RecursionError:
        return []
    return results


def source_excerpt(content, matches, *, strategy="ast", query=""):
    # AST line numbers track physical source lines, including Unicode inside literals.
    parts = content.split("\n")
    lines = [line + "\n" for line in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    if len(content.encode()) <= FILE_CONTEXT_BYTES:
        return Excerpt(content, [(1, len(lines))] if lines else [])
    anchors = sorted(set(matches or [1]))
    windows = []
    for anchor in anchors:
        begin, end = max(1, anchor - 14), min(len(lines), anchor + 24)
        if windows and begin <= windows[-1][1] + 1:
            windows[-1] = (windows[-1][0], end)
        else:
            windows.append((begin, end))
    functions = []
    if strategy == "ast":
        terms = search_terms(query) - STOP
        definitions = function_ranges(content)
        exact = [(begin, end) for name, begin, end in definitions if name.rsplit(".", 1)[-1].lower() in terms]
        nearby = []
        for anchor in anchors:
            containing = [(begin, end) for _, begin, end in definitions if begin <= anchor <= end]
            if containing:
                nearby.append(min(containing, key=lambda span: span[1] - span[0]))
        functions = list(dict.fromkeys(exact + nearby))

    chunks = []
    shown = []
    remaining = FILE_CONTEXT_BYTES
    for begin, end in functions + windows:
        if any(low <= begin and end <= high for low, high in shown):
            continue
        header = f"--- original lines {begin}–{end} ---\n"
        chunk = header + "".join(lines[begin - 1:end])
        size = len(chunk.encode()) + bool(chunks)
        if size <= remaining:
            chunks.append(chunk)
            shown.append((begin, end))
            remaining -= size
        elif (begin, end) not in functions and remaining > len(header.encode()) + 1:
            header_size = len(header.encode()) + bool(chunks)
            visible = []
            for line in lines[begin - 1:end]:
                line_size = len(line.encode())
                if header_size + line_size > remaining:
                    break
                visible.append(line)
                header_size += line_size
            if visible:
                last = begin + len(visible) - 1
                chunks.append(f"--- original lines {begin}–{last} ---\n" + "".join(visible))
                shown.append((begin, last))
                remaining -= header_size
    return Excerpt("\n".join(chunks), shown)
