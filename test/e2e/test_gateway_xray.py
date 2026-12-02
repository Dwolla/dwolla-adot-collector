"""The fallback gateway config (/etc/otel-gateway-xray.yaml): same decisions, exported through awsxray."""
import time

from conftest import Compose, Sink, TraceBuilder, send_traces, wait_until

DECISION_WAIT_S = 30


def run(fake_xray, traces):
    with Compose("gateway-xray.yaml", {"FAKE_XRAY_PORT": str(fake_xray.port)}) as c:
        c.up()
        send_traces(c.port("gateway", 4318), traces)
        time.sleep(DECISION_WAIT_S + 12)
    return fake_xray.segments_by_trace()


def test_keeps_errors_drops_plain_and_extracts_links(fake_xray):
    b = TraceBuilder(seed=30)
    target = b.trace(error=True)
    linking = b.trace(error=True, link_to=target)
    plain = b.trace()
    kept = run(fake_xray, [target, linking, plain])
    assert target.trace_id in kept and linking.trace_id in kept
    assert plain.trace_id not in kept
    root = next(d for d in kept[linking.trace_id] if "parent_id" not in d)
    assert target.trace_id[8:] in str(root.get("annotations", {}).get("linked_trace_ids", ""))


def test_only_spans_with_links_get_linked_trace_ids(fake_xray, e2e_out):
    """transform/flatten-linked-trace-ids flattens the links a span has; setting a missing value would write an empty
    linked_trace_ids. The awsxray exporter drops an empty attribute, so the spans are read from a sink the traces also
    fan out to."""
    b = TraceBuilder(seed=33)
    target = b.trace(spans=1, error=True)
    linking = b.trace(spans=1, error=True, link_to=target)
    sink = Sink(e2e_out, "sink")
    with Compose("gateway-xray-sink.yaml", {"FAKE_XRAY_PORT": str(fake_xray.port), "E2E_OUT": str(e2e_out)}) as c:
        c.up()
        send_traces(c.port("gateway", 4318), [target, linking])
        wait_until(lambda: {target.trace_id, linking.trace_id} <= set(sink.spans_by_trace())
                   and {target.trace_id, linking.trace_id} <= set(fake_xray.segments_by_trace()),
                   timeout_s=DECISION_WAIT_S + 30)
    spans = sink.spans_by_trace()
    (linking_span,) = spans[linking.trace_id]
    (target_span,) = spans[target.trace_id]
    linked = next(a["value"] for a in linking_span["attributes"] if a["key"] == "linked_trace_ids")
    assert target.trace_id in linked["stringValue"]
    assert "linked_trace_ids" not in {a["key"] for a in target_span.get("attributes", [])}
    (target_segment,) = fake_xray.segments_by_trace()[target.trace_id]
    assert "linked_trace_ids" not in target_segment.get("annotations", {})


def test_never_sends_more_than_50_segments_per_request(fake_xray):
    big = TraceBuilder(seed=31).trace(spans=120, error=True)
    kept = run(fake_xray, [big])
    assert len(kept[big.trace_id]) == 120
    assert max(len(r) for r in fake_xray.requests) <= 50
