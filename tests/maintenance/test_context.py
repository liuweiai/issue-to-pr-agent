from issue_agent.context import FILE_CONTEXT_BYTES, source_excerpt


def test_ast_keeps_decorator_and_complete_body_under_same_budget():
    padding = '# ' + 'long unrelated text ' * 10 + '\n'
    source = padding * 200 + "@decorate\nasync def fractional(x):\n" + "    x += 1\n" * 60 + "    return x\n"
    anchor = 202
    window = source_excerpt(source, [anchor], strategy="window", query="fractional")
    ast = source_excerpt(source, [anchor], query="fractional")
    assert "    return x" not in window.text
    assert "@decorate\nasync def fractional(x):" in ast.text
    assert "    return x\n" in ast.text
    assert (201, 263) in ast.ranges
    assert len(ast.text.encode()) <= FILE_CONTEXT_BYTES
