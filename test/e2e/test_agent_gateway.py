"""The agent → gateway config (/etc/otel-agent-gateway.yaml)."""
import json
import time

from conftest import Compose, Sink, TraceBuilder, send_traces, wait_until


def env(fake_xray, e2e_out, **extra):
    return {"FAKE_XRAY_PORT": str(fake_xray.port), "E2E_OUT": str(e2e_out), **extra}


def kept_by_direct_agent(e2e_out, expected_ids, settle_s=8):
    time.sleep(settle_s)
    return {k: v for k, v in Sink(e2e_out, "direct").spans_by_trace().items() if k in expected_ids}


def kept_by_gateways(e2e_out, expected_ids, settle_s=8):
    time.sleep(settle_s)
    sinks = [Sink(e2e_out, "gw-1").spans_by_trace(), Sink(e2e_out, "gw-2").spans_by_trace()]
    return [{k: v for k, v in s.items() if k in expected_ids} for s in sinks]


def test_every_span_of_a_trace_reaches_the_same_gateway(fake_xray, e2e_out):
    builder = TraceBuilder(seed=10)
    traces = [builder.trace(spans=5) for _ in range(200)]
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up()
        port = c.port("agent", 55681)
        for i in range(5):  # one span of every trace per request, so a trace's spans arrive in different batches
            send_traces(port, traces, spans_of=lambda t, i=i: t.spans[i:i + 1])
        gw1, gw2 = kept_by_gateways(e2e_out, {t.trace_id for t in traces})
    assert gw1 and gw2, "both gateways should receive traces"
    assert not set(gw1) & set(gw2), "a trace was split across gateways"
    assert set(gw1) | set(gw2) == {t.trace_id for t in traces}
    assert all(len(spans) == 5 for spans in [*gw1.values(), *gw2.values()])


def test_direct_and_gateway_agents_keep_the_same_traces(fake_xray, e2e_out):
    builder = TraceBuilder(seed=11)
    traces = [builder.trace(spans=2) for _ in range(500)]
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out)) as c:
        c.up()
        send_traces(c.port("agent", 55681), traces)
        send_traces(c.port("agent-direct", 55681), traces)
        gw1, gw2 = kept_by_gateways(e2e_out, {t.trace_id for t in traces})
        via_direct = set(kept_by_direct_agent(e2e_out, {t.trace_id for t in traces}))
    via_gateway = set(gw1) | set(gw2)
    assert 150 <= len(via_gateway) <= 250, len(via_gateway)
    assert via_gateway == via_direct


def test_agent_starts_before_any_gateway_exists(fake_xray, e2e_out):
    builder = TraceBuilder(seed=12)
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up("agent")  # gw-1 and gw-2 aren't running, so gateway.otel.internal doesn't resolve
        time.sleep(10)
        assert c.exit_code("agent") is None, c.logs("agent")
        c.up("gw-1", "gw-2")
        time.sleep(10)  # > resolver interval (5 s)
        traces = [builder.trace(spans=2) for _ in range(20)]
        send_traces(c.port("agent", 55681), traces)
        wait_until(lambda: len(set(Sink(e2e_out, "gw-1").spans_by_trace()) | set(Sink(e2e_out, "gw-2").spans_by_trace())) == 20,
                   timeout_s=30)


def loadbalancing_retries(logs):
    """The fields of every "Will retry" log line from the loadbalancing exporter's own retry (not its per-gateway
    exporters'). A collector log line ends with its fields as a JSON object."""
    fields = (json.loads(line[line.index("{"):]) for line in logs.splitlines() if "Will retry" in line)
    return [f for f in fields if f.get("otelcol.component.id") == "loadbalancing"]


def test_loadbalancing_retries_back_off_while_no_gateway_resolves(fake_xray, e2e_out):
    """With no gateway in the ring, every export fails. The retry must wait between attempts rather than spin a CPU
    core and flood the log."""
    trace = TraceBuilder(seed=14).trace(spans=1)
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up("agent")  # gw-1 and gw-2 aren't running, so gateway.otel.internal doesn't resolve
        send_traces(c.port("agent", 55681), [trace])
        wait_until(lambda: loadbalancing_retries(c.logs("agent")), timeout_s=30)
        time.sleep(10)
        retries = loadbalancing_retries(c.logs("agent"))
    immediate = [r for r in retries if r["interval"] == "0s"]
    assert not immediate, f"{len(immediate)} of {len(retries)} retries had no backoff, e.g. {immediate[0]}"
    # The standard backoff (5 s initial, x1.5, ±50% jitter) logs at most 4 retries in the ~11 s observed; an immediate
    # retry logs thousands.
    assert len(retries) <= 5, [r["interval"] for r in retries]


def attributes_of(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span.get("attributes", [])}


def test_a_span_without_a_status_code_does_not_gain_one(fake_xray, e2e_out):
    """transform/status-code-is-int only converts a status code that is there: setting a missing one would write an
    empty attribute, which marks the span as an HTTP call with status 0."""
    trace = TraceBuilder(seed=14).trace(spans=1)
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up()
        send_traces(c.port("agent", 55681), [trace])
        gw1, gw2 = kept_by_gateways(e2e_out, {trace.trace_id})
    (span,) = {**gw1, **gw2}[trace.trace_id]
    assert "http.response.status_code" not in {a["key"] for a in span.get("attributes", [])}


def test_a_non_numeric_status_code_passes_through_unchanged(fake_xray, e2e_out):
    """Int() yields nil for a string that isn't a number; setting that would replace the original with an empty
    attribute."""
    trace = TraceBuilder(seed=15).trace(spans=1, root_attrs={"http.response.status_code": "not-a-number"})
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up()
        send_traces(c.port("agent", 55681), [trace])
        gw1, gw2 = kept_by_gateways(e2e_out, {trace.trace_id})
    (span,) = {**gw1, **gw2}[trace.trace_id]
    assert attributes_of(span)["http.response.status_code"] == "not-a-number"


def test_both_agent_configs_transform_spans_identically(fake_xray, e2e_out):
    """The gateway agent applies the same span transforms as the default config: the same trace sent to both comes out
    with the same span attributes."""
    trace = TraceBuilder(seed=13).trace(spans=1, root_attrs={
        "client.http.uri": "https://example.com/x", "client.http.method": "GET", "http.status_code": "200",
        "peer.service": "foo!bar"})
    with Compose("agent-gateway.yaml", env(fake_xray, e2e_out, INTERIM_TRACE_SAMPLING_PERCENT="100")) as c:
        c.up()
        send_traces(c.port("agent", 55681), [trace])
        send_traces(c.port("agent-direct", 55681), [trace])
        gw1, gw2 = kept_by_gateways(e2e_out, {trace.trace_id})
        direct = kept_by_direct_agent(e2e_out, {trace.trace_id}, settle_s=0)
    (via_gateway,) = {**gw1, **gw2}[trace.trace_id]
    (via_direct,) = direct[trace.trace_id]
    attrs = attributes_of(via_gateway)
    assert attrs["url.full"] == "https://example.com/x"
    assert attrs["http.request.method"] == "GET"
    status = next(a["value"] for a in via_gateway["attributes"] if a["key"] == "http.response.status_code")
    assert status == {"intValue": "200"}  # transform/status-code-is-int; OTLP/JSON writes int64 as a string
    assert attrs["peer.service"] == "foo:bar"
    assert attrs["deployment.environment.name"] == "Test"
    assert not {"client.http.uri", "client.http.method", "http.status_code"} & attrs.keys()
    assert "linked_trace_ids" not in attrs
    assert attributes_of(via_direct) == attrs
