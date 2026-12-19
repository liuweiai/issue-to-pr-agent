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


def _definitions(content):
    try:
        tree = ast.parse(content)
    except (SyntaxError, RecursionError, ValueError):
        return []
    results = []

    def scan(node, scope):
        if isinstance(node, (ast.ClassDef, *FUNCTIONS)):
            scope = (*scope, node.name)
        if isinstance(node, FUNCTIONS):
            results.append((".".join(scope), node))
        for child in ast.iter_child_nodes(node):
            scan(child, scope)

    try:
        scan(tree, ())
    except RecursionError:
        return []
    return results


def _span(node):
    return min((item.lineno for item in node.decorator_list), default=node.lineno), node.end_lineno


def function_ranges(content):
    return [(name, *_span(node)) for name, node in _definitions(content)]


def _linked(nodes, roots, terms):
    """Two local call hops only. Skip ambiguous targets and arbitrary object attributes."""
    by_name, names = {}, {}
    for name, node in nodes:
        by_name[name] = node if name not in by_name else None
        names[_span(node)] = name
    constructors = [name for name, node in by_name.items() if node and name.endswith(".__init__")
                    and name.split(".")[-2].lower() in terms]
    frontier = list(dict.fromkeys([names[span] for span in roots] + constructors))
    seen = set(frontier)
    result = [_span(by_name[name]) for name in constructors]
    for _ in range(2):
        more = []
        for name in frontier:
            if not (node := by_name[name]):
                continue
            for call in (c for c in ast.walk(node) if isinstance(c, ast.Call)):
                target = call.func
                if isinstance(target, ast.Name):
                    key = target.id
                    if key not in by_name:
                        key += ".__init__"
                elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                      and target.value.id in {"self", "cls"} and "." in name):
                    key = name.rsplit(".", 1)[0] + "." + target.attr
                else:
                    continue
                if key in seen or not by_name.get(key):
                    continue
                seen.add(key)
                more.append(key)
                result.append(_span(by_name[key]))
                if len(result) >= 8:
                    return result[:8]
        frontier = more
    return result[:8]


def _uncovered(begin, end, selected):
    for low, high in sorted(selected):
        if high < begin:
            continue
        if low > end:
            break
        if low > begin:
            yield begin, low - 1
        begin = high + 1
    if begin <= end:
        yield begin, end


def source_excerpt(content, matches, *, strategy="ast", query=""):
    # AST line numbers track physical source lines, including Unicode inside literals.
    parts = content.split("\n")
    lines = [line + "\n" for line in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    if len(content.encode()) <= FILE_CONTEXT_BYTES:
        return Excerpt(content, [(1, len(lines))] if lines else [])
    anchors = sorted({n for n in matches or [] if 1 <= n <= len(lines)}) or [1]
    windows = []
    for anchor in anchors:
        begin, end = max(1, anchor - 14), min(len(lines), anchor + 24)
        if windows and begin <= windows[-1][1] + 1:
            windows[-1] = (windows[-1][0], end)
        else:
            windows.append((begin, end))
    functions = []
    if strategy in {"ast", "linked-ast"}:
        terms = search_terms(query) - STOP
        nodes = _definitions(content)
        definitions = [(name, *_span(node)) for name, node in nodes]
        exact = [(begin, end) for name, begin, end in definitions if name.rsplit(".", 1)[-1].lower() in terms]
        nearby = []
        for anchor in anchors:
            containing = [(begin, end) for _, begin, end in definitions if begin <= anchor <= end]
            if containing:
                nearby.append(min(containing, key=lambda span: span[1] - span[0]))
        functions = list(dict.fromkeys(exact + nearby))
        if strategy == "linked-ast":
            functions.extend(_linked(nodes, functions, terms))

    chunks = []
    shown = []
    remaining = FILE_CONTEXT_BYTES
    def chunks_to_try():
        for begin, end in functions + windows:
            if strategy == "linked-ast":
                yield from _uncovered(begin, end, shown)
            else:
                yield begin, end

    for begin, end in chunks_to_try():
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
    if strategy == "linked-ast":
        merged = []
        for begin, end in sorted(shown):
            if merged and merged[-1][1] + 1 >= begin:
                merged[-1] = merged[-1][0], max(merged[-1][1], end)
            else:
                merged.append((begin, end))
        shown = merged
        chunks = [f"--- original lines {begin}–{end} ---\n" + "".join(lines[begin - 1:end])
                  for begin, end in shown]
    return Excerpt("\n".join(chunks), shown)
