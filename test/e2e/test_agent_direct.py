"""The default agent config (/etc/otel-config.yaml): what it forwards to X-Ray's OTLP endpoint."""
import time

from conftest import Compose, Sink, TraceBuilder, send_traces, wait_until

BATCH_TIMEOUT_S = 5


def span_count(sink):
    return sum(len(spans) for spans in sink.spans_by_trace().values())


def attributes_of(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span.get("attributes", [])}


def run_direct(e2e_out, traces, env=None, send=None):
    """Runs the default config, sends the traces, and returns the OTLP spans that arrived, by trace ID."""
    sink = Sink(e2e_out, "sink")
    with Compose("agent-direct.yaml", {"E2E_OUT": str(e2e_out), **(env or {})}) as compose:
        compose.up()
        (send or (lambda c: send_traces(c.port("agent-a", 55681), traces)))(compose)
        wait_until(lambda: span_count(sink) > 0, timeout_s=30)
        # Settled once a full batch timeout passes with no new spans.
        previous = -1
        while previous != span_count(sink):
            previous = span_count(sink)
            time.sleep(BATCH_TIMEOUT_S + 1)
    expected = {t.trace_id for t in traces}
    return {k: v for k, v in sink.spans_by_trace().items() if k in expected}


def test_forwards_every_span_with_the_environment_attribute(e2e_out):
    builder = TraceBuilder(seed=1)
    traces = [builder.trace(spans=3) for _ in range(5)]
    kept = run_direct(e2e_out, traces, env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    assert set(kept) == {t.trace_id for t in traces}
    for spans in kept.values():
        assert len(spans) == 3
        assert all(attributes_of(s).get("deployment.environment.name") == "Test" for s in spans)


def test_default_keeps_about_40_percent_of_traces_and_whole_traces_only(e2e_out):
    builder = TraceBuilder(seed=2)
    traces = [builder.trace(spans=3) for _ in range(1000)]
    kept = run_direct(e2e_out, traces)
    assert 350 <= len(kept) <= 450, len(kept)
    assert all(len(spans) == 3 for spans in kept.values())


def test_percent_100_keeps_every_trace(e2e_out):
    builder = TraceBuilder(seed=3)
    traces = [builder.trace(spans=3) for _ in range(300)]
    kept = run_direct(e2e_out, traces, env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    assert len(kept) == 300


BATCH_KEYS = {
    "com.dwolla.batch.job.name": "foo-job",
    "com.dwolla.batch.job.run.id": "run-1",
    "com.dwolla.batch.partition.id": "p-7",
    "com.dwolla.batch.unit.index": 3,
}


def test_batch_keys_arrive_as_span_attributes(e2e_out):
    trace = TraceBuilder(seed=5).trace(spans=1, root_attrs=BATCH_KEYS)
    kept = run_direct(e2e_out, [trace], env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    attributes = attributes_of(kept[trace.trace_id][0])
    for key, value in BATCH_KEYS.items():
        assert attributes.get(key) == (str(value) if isinstance(value, int) else value), (key, attributes)


def test_span_links_arrive_intact_and_are_not_copied_into_an_attribute(e2e_out):
    """Transaction Search stores links natively, so the config no longer flattens them into linked_trace_ids."""
    builder = TraceBuilder(seed=6)
    linked = builder.trace(spans=1)
    trace = builder.trace(spans=1, link_to=linked)
    kept = run_direct(e2e_out, [trace], env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    (span,) = kept[trace.trace_id]
    assert span["links"][0]["traceId"] == linked.trace_id
    assert span["links"][0]["spanId"] == linked.spans[0]["spanId"]
    assert "linked_trace_ids" not in attributes_of(span)


def test_a_span_without_a_status_code_does_not_gain_one(e2e_out):
    """transform/status-code-is-int only converts a status code that is there: setting a missing one would write an
    empty attribute, which marks the span as an HTTP call with status 0."""
    trace = TraceBuilder(seed=7).trace(spans=1)
    kept = run_direct(e2e_out, [trace], env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    (span,) = kept[trace.trace_id]
    assert "http.response.status_code" not in {a["key"] for a in span.get("attributes", [])}


def test_a_non_numeric_status_code_passes_through_unchanged(e2e_out):
    """Int() yields nil for a string that isn't a number; setting that would replace the original with an empty
    attribute."""
    trace = TraceBuilder(seed=8).trace(spans=1, root_attrs={"http.response.status_code": "not-a-number"})
    kept = run_direct(e2e_out, [trace], env={"INTERIM_TRACE_SAMPLING_PERCENT": "100"})
    (span,) = kept[trace.trace_id]
    assert attributes_of(span)["http.response.status_code"] == "not-a-number"


def test_two_agents_agree_on_every_trace(e2e_out):
    """Roots go to one agent and children to another (a trace crossing tiers); each trace is kept whole or not at all."""
    builder = TraceBuilder(seed=4)
    traces = [builder.trace(spans=3) for _ in range(500)]

    def split(compose):
        send_traces(compose.port("agent-a", 55681), traces, spans_of=lambda t: t.spans[:1])
        send_traces(compose.port("agent-b", 55681), traces, spans_of=lambda t: t.spans[1:])

    kept = run_direct(e2e_out, traces, send=split)
    assert 150 <= len(kept) <= 250, len(kept)
    assert all(len(spans) == 3 for spans in kept.values())
