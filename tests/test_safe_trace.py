from lumen.services.safe_trace import safe_exception_trace


def _provider_call(schema):
    raise ValueError(f"provider rejected tools: secret-prompt-text {schema}")


def _convert(schema):
    try:
        _provider_call(schema)
    except ValueError as exc:
        raise TypeError("cannot merge sk-live-credential") from exc


def test_trace_names_where_an_error_came_from_without_its_message():
    try:
        _convert({"const": "PRIMARY"})
    except TypeError as exc:
        trace = safe_exception_trace(exc)
    outer, inner = trace.split(" <- ")
    assert outer.startswith("TypeError@") and outer.endswith(":_convert")
    assert inner.startswith("ValueError@") and inner.endswith(":_provider_call")
    assert "tests/" not in trace or "test_safe_trace.py" in trace
    assert "test_safe_trace.py:" in trace
    for secret in ("secret-prompt-text", "sk-live-credential", "PRIMARY"):
        assert secret not in trace


def test_trace_stops_on_a_cause_cycle():
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert safe_exception_trace(first).count("RuntimeError@") == 2
