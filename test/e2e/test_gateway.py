"""The gateway config (/etc/otel-gateway.yaml): tail-sampling decisions, exported over OTLP."""
import json
import time

from conftest import Compose, Sink, TraceBuilder, send_metrics, send_traces, wait_until

DECISION_WAIT_S = 30
BATCH = "foo-batch"
KEPT = "foo-ci"
BASE_ENV = {
    "TAIL_SAMPLING_SPANS_PER_SEC": "600",
    "TAIL_SAMPLING_API_PERCENT": "100",
    "TAIL_SAMPLING_NEW_TRACES_PER_SEC": "100",
    "TAIL_SAMPLING_BATCH_PERCENT": "0",
    "TAIL_SAMPLING_BATCH_SERVICES_REGEX": rf"\A({BATCH}|bar-batch)\z",
}


def attrs(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span.get("attributes", [])}


def scope_attr_by_trace(sink, key):
    """A scope attribute the tail-sampling processor recorded per kept trace (written on the scope, not the span)."""
    by_trace = {}
    for line in sink.traces_file.read_text().splitlines():
        for rs in json.loads(line).get("resourceSpans", []):
            for ss in rs.get("scopeSpans", []):
                value = attrs(ss.get("scope", {})).get(key)
                for span in ss["spans"]:
                    by_trace[span["traceId"]] = value
    return by_trace


def composite_policies(sink):
    """The composite sub-policy that kept each trace."""
    return scope_attr_by_trace(sink, "tailsampling.composite_policy")


def top_level_policies(sink):
    """The top-level policy that kept each trace."""
    return scope_attr_by_trace(sink, "tailsampling.policy")


SAMPLED_METRIC = "otelcol_processor_tail_sampling_count_traces_sampled"


def traces_evaluated_by_policy(sink):
    """Traces each top-level policy has evaluated so far, sampled or not.

    The counter is cumulative per series (policy, decision, sampled), so take each series' latest data point, then
    sum over the rest.
    """
    latest = {}  # (policy, decision, sampled) -> (time, value)
    for rm in sink.metrics():
        for sm in rm.get("scopeMetrics", []):
            for metric in sm.get("metrics", []):
                if metric["name"] != SAMPLED_METRIC:
                    continue
                for dp in metric["sum"]["dataPoints"]:
                    a = attrs(dp)
                    series = (a["policy"], a["decision"], a["sampled"])
                    point = (int(dp["timeUnixNano"]), int(dp["asInt"] if "asInt" in dp else dp["asDouble"]))  # the scrape delivers doubles
                    if series not in latest or point > latest[series]:
                        latest[series] = point
    evaluated = {}
    for (policy, _, _), (_, value) in latest.items():
        evaluated[policy] = evaluated.get(policy, 0) + value
    return evaluated


def run_gateway(e2e_out, traces, **env):
    with Compose("gateway.yaml", {"E2E_OUT": str(e2e_out), **BASE_ENV, **env}) as c:
        c.up()
        send_traces(c.port("gateway", 4318), traces)
        time.sleep(DECISION_WAIT_S + 12)
        return Sink(e2e_out, "sink")


def crafted(seed):
    b = TraceBuilder(seed)
    return {
        "error": b.trace(error=True),
        "slow": b.trace(duration_ms=6000),
        "flagged": b.trace(root_attrs={"com.dwolla.keep": True}),
        "plain": b.trace(),
        "structural": b.trace(service=BATCH, root_attrs={"com.dwolla.sampling.tier": "structural"}),
        "chunk": b.trace(service=BATCH, root_attrs={"com.dwolla.sampling.tier": "chunk"}),
        "oversized": b.trace(spans=1001, error=True),
    }


def test_decisions_with_baseline_off(e2e_out):
    t = crafted(seed=20)
    t["slow_error"] = TraceBuilder(seed=200).trace(duration_ms=6000, error=True)
    # Error traces are uncapped, so only drop-oversized rejects the 1001-span error trace.
    sink = run_gateway(e2e_out, list(t.values()), TAIL_SAMPLING_BASELINE_PERCENT="0",
                       TAIL_SAMPLING_SPANS_PER_SEC="10000")
    kept = sink.spans_by_trace()
    for name in ("error", "slow_error", "slow", "flagged", "structural"):
        assert t[name].trace_id in kept, name
        assert len(kept[t[name].trace_id]) == len(t[name].spans), name
    for name in ("plain", "chunk", "oversized"):
        assert t[name].trace_id not in kept, name
    assert top_level_policies(sink)[t["error"].trace_id] == "errors"
    assert top_level_policies(sink)[t["slow_error"].trace_id] == "errors"
    assert composite_policies(sink)[t["error"].trace_id] is None  # kept before the composite was consulted
    assert composite_policies(sink)[t["slow"].trace_id] == "slow"


def test_baseline_keeps_ordinary_traces_but_never_batch_chunks(e2e_out):
    t = crafted(seed=21)
    lookalike = TraceBuilder(seed=210).trace(service=f"{BATCH}-api")  # contains the batch name, isn't a batch service
    sink = run_gateway(e2e_out, [t["plain"], t["chunk"], lookalike], TAIL_SAMPLING_BASELINE_PERCENT="100")
    kept = sink.spans_by_trace()
    assert t["plain"].trace_id in kept
    assert t["chunk"].trace_id not in kept
    assert lookalike.trace_id in kept  # the anchored regex doesn't match substrings


def test_unset_batch_regex_excludes_nothing_from_baseline(e2e_out):
    t = crafted(seed=22)
    sink = run_gateway(e2e_out, [t["plain"], t["chunk"]], TAIL_SAMPLING_BASELINE_PERCENT="100",
                       TAIL_SAMPLING_BATCH_SERVICES_REGEX="")
    kept = sink.spans_by_trace()
    assert t["plain"].trace_id in kept
    assert t["chunk"].trace_id in kept  # with no batch services configured, it's an ordinary trace


def test_gateway_keeps_only_error_traces_without_its_cap(e2e_out):
    t = crafted(seed=23)
    sink = run_gateway(e2e_out, [t["error"], t["plain"]], TAIL_SAMPLING_BASELINE_PERCENT="100",
                       TAIL_SAMPLING_SPANS_PER_SEC="")
    # An unset cap resolves to 0, so every slice fails closed; error traces aren't capped.
    assert set(sink.spans_by_trace()) == {t["error"].trace_id}


def test_error_traces_never_reach_the_composite(e2e_out):
    t = crafted(seed=24)
    sink = run_gateway(e2e_out, [t["error"], t["plain"]], TAIL_SAMPLING_BASELINE_PERCENT="0")
    assert set(sink.spans_by_trace()) == {t["error"].trace_id}
    # sample_on_first_match stops at `errors`, so the composite never evaluates (or spends budget on) an error trace.
    # `errors` evaluates both traces (it keeps one, passes on the other); `keep` only ever sees the plain trace.
    assert traces_evaluated_by_policy(sink) == {"drop-oversized": 2, "errors": 2, "keep-services": 1, "keep": 1}


def test_empty_service_name_is_not_kept_by_default(e2e_out):
    t = crafted(seed=26)
    unnamed = TraceBuilder(seed=261).trace(service="")
    sink = run_gateway(e2e_out, [t["error"], unnamed], TAIL_SAMPLING_SPANS_PER_SEC="",
                       TAIL_SAMPLING_BASELINE_PERCENT="0")
    # The tail sampler matches resource attributes even when empty, so a default that matched "" would keep this.
    assert set(sink.spans_by_trace()) == {t["error"].trace_id}


def test_empty_service_name_is_not_a_batch_service_by_default(e2e_out):
    unnamed = TraceBuilder(seed=271).trace(service="")
    sink = run_gateway(e2e_out, [unnamed], TAIL_SAMPLING_BASELINE_PERCENT="100",
                       TAIL_SAMPLING_BATCH_SERVICES_REGEX="",  # "" unsets it (Compose drops empty values): default applies
                       TAIL_SAMPLING_KEEP_SERVICES_REGEX=r"\A(unrelated-service)\z")  # keep-services mustn't keep it
    assert unnamed.trace_id in sink.spans_by_trace()  # baseline treats it as an ordinary trace
    assert composite_policies(sink)[unnamed.trace_id] == "baseline"


def test_keep_services_are_kept_without_any_budget(e2e_out):
    t = crafted(seed=25)
    kept_trace = TraceBuilder(seed=250).trace(service=KEPT)
    lookalike = TraceBuilder(seed=251).trace(service=f"{KEPT}-api")
    sink = run_gateway(e2e_out, [kept_trace, lookalike, t["plain"]], TAIL_SAMPLING_SPANS_PER_SEC="",
                       TAIL_SAMPLING_BASELINE_PERCENT="100",
                       TAIL_SAMPLING_KEEP_SERVICES_REGEX=rf"\A({KEPT}|bar-ci)\z")
    kept = sink.spans_by_trace()
    assert kept_trace.trace_id in kept
    assert len(kept[kept_trace.trace_id]) == len(kept_trace.spans)
    assert lookalike.trace_id not in kept       # anchored: a substring isn't a match
    assert t["plain"].trace_id not in kept      # cap 0: the composite keeps nothing
    assert top_level_policies(sink)[kept_trace.trace_id] == "keep-services"


def test_keep_services_still_drops_oversized_traces(e2e_out):
    oversized = TraceBuilder(seed=260).trace(service=KEPT, spans=1001)
    sink = run_gateway(e2e_out, [oversized], TAIL_SAMPLING_KEEP_SERVICES_REGEX=rf"\A{KEPT}\z")
    assert oversized.trace_id not in sink.spans_by_trace()


def test_unset_keep_regex_keeps_nothing_extra(e2e_out):
    plain_kept_service = TraceBuilder(seed=270).trace(service=KEPT)
    error_control = TraceBuilder(seed=280).trace(error=True)  # proves traces reach the sink at all
    sink = run_gateway(e2e_out, [plain_kept_service, error_control], TAIL_SAMPLING_SPANS_PER_SEC="",
                       TAIL_SAMPLING_BASELINE_PERCENT="100")
    assert set(sink.spans_by_trace()) == {error_control.trace_id}


def test_self_metrics_carry_the_gateway_role(e2e_out):
    with Compose("gateway.yaml", {"E2E_OUT": str(e2e_out), **BASE_ENV, "TAIL_SAMPLING_BASELINE_PERCENT": "10"}) as c:
        c.up()

        def role_seen():
            for rm in Sink(e2e_out, "sink").metrics():
                resource = {a["key"]: next(iter(a["value"].values())) for a in rm["resource"].get("attributes", [])}
                if resource.get("com.dwolla.otel.collector.role") == "gateway":
                    return True
            return False

        wait_until(role_seen, timeout_s=30)


# The Jenkins OpenTelemetry plugin's per-label executor gauges: one series per agent label (and status, for count).
# Labels overlap, so summing them overcounts.
JENKINS_PER_LABEL_EXECUTOR_GAUGES = (
    "jenkins.executor.available",
    "jenkins.executor.busy",
    "jenkins.executor.connecting",
    "jenkins.executor.count",
    "jenkins.executor.defined",
    "jenkins.executor.idle",
    "jenkins.executor.online",
    "jenkins.executor.queue",
)


def data_points_by_metric(sink):
    by_name = {}
    for rm in sink.metrics():
        for sm in rm.get("scopeMetrics", []):
            for metric in sm.get("metrics", []):
                data = metric.get("gauge") or metric.get("sum") or {}
                by_name.setdefault(metric["name"], []).extend(attrs(dp) for dp in data.get("dataPoints", []))
    return by_name


def test_per_label_jenkins_executor_gauges_are_dropped(e2e_out):
    per_label = [(name, 1, {"label": label}) for name in JENKINS_PER_LABEL_EXECUTOR_GAUGES
                 for label in ("linux", "linux&&docker")]
    per_label.append(("jenkins.executor.count", 1, {"label": "linux", "status": "busy"}))
    kept = [
        ("jenkins.executor.total", 6, {"status": "busy"}),  # the aggregate across all executors
        ("jenkins.node", 3, {"status": "online"}),
        ("foo.requests", 1, {"label": "linux"}),  # a non-Jenkins metric may carry a label attribute
    ]
    with Compose("gateway.yaml", {"E2E_OUT": str(e2e_out), **BASE_ENV, "TAIL_SAMPLING_BASELINE_PERCENT": "10"}) as c:
        c.up()
        send_metrics(c.port("gateway", 4318), "jenkins", per_label + kept)
        sink = Sink(e2e_out, "sink")
        # Every gauge went out in one request, so once the kept ones arrive, any per-label ones would have too.
        wait_until(lambda: {name for name, _, _ in kept} <= set(data_points_by_metric(sink)), timeout_s=30)
    received = data_points_by_metric(sink)
    assert received["jenkins.executor.total"] == [{"status": "busy"}]
    assert received["jenkins.node"] == [{"status": "online"}]
    assert received["foo.requests"] == [{"label": "linux"}]
    assert not set(JENKINS_PER_LABEL_EXECUTOR_GAUGES) & set(received)
