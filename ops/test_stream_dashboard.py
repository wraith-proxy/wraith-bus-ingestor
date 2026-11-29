"""Static guards for the stream's lag and throughput view (spec #99, ticket #105).

Prometheus scrapes the broker, Grafana draws from Prometheus. A typo in either never errors:
a misspelt metric is just an empty panel. So every metric the dashboard queries must appear
in ``ops/prometheus/public_metrics_names.txt``, the names a real broker served on
``/public_metrics`` (see that file's header for how it was captured), and every panel must
draw from the provisioned Prometheus datasource.
"""

import json
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
PROMETHEUS_YML = REPO / "ops/prometheus/prometheus.yml"
METRIC_NAMES = REPO / "ops/prometheus/public_metrics_names.txt"
PROVISIONING = REPO / "ops/grafana/provisioning"
DASHBOARD = PROVISIONING / "dashboards/wraith-stream.json"
STREAM_SETUP = REPO / "ops/stream_setup.sh"

# PromQL words that look like identifiers but are not metric names.
PROMQL_KEYWORDS = {
    "by", "without", "on", "ignoring", "group_left", "group_right", "bool", "offset",
    "and", "or", "unless",
}  # fmt: skip


def _captured_names():
    lines = METRIC_NAMES.read_text().splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def _panels():
    return [p for p in json.loads(DASHBOARD.read_text())["panels"] if p["type"] != "row"]


def metric_names(expr):
    """The metric names a PromQL expression reads.

    Label matchers, string literals, durations and the label lists of ``by``/``on``-style
    clauses are dropped first; what is left that is not a function call or a keyword is a
    metric name.
    """
    expr = re.sub(r'"(?:[^"\\]|\\.)*"', "", expr)
    expr = re.sub(r"\{[^}]*\}|\[[^\]]*\]", "", expr)
    expr = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", expr)
    found = re.findall(r"\b[A-Za-z_:][A-Za-z0-9_:]*\b(?!\s*\()", expr)
    return set(found) - PROMQL_KEYWORDS


def test_metric_name_extraction():
    expr = (
        'max by (redpanda_group) (redpanda_kafka_consumer_group_lag_max{redpanda_group=~".+"})'
        ' + sum(rate(redpanda_kafka_records_produced_total{redpanda_topic="x"}[5m]))'
        " - on (redpanda_topic) other_metric offset 1h"
    )
    assert metric_names(expr) == {
        "redpanda_kafka_consumer_group_lag_max",
        "redpanda_kafka_records_produced_total",
        "other_metric",
    }


def test_captured_names_are_sorted_and_include_the_lag_gauges():
    names = _captured_names()
    assert names == sorted(set(names))
    # Present only once consumer_lag is enabled AND a group has committed: proof the
    # capture was taken from a broker set up the way ops/stream_setup.sh leaves it.
    assert "redpanda_kafka_consumer_group_lag_max" in names
    assert "redpanda_kafka_consumer_group_lag_sum" in names


def test_prometheus_scrapes_the_broker_at_the_lag_collection_interval():
    jobs = {j["job_name"]: j for j in yaml.safe_load(PROMETHEUS_YML.read_text())["scrape_configs"]}
    redpanda = jobs["redpanda"]
    assert redpanda["metrics_path"] == "/public_metrics"
    assert redpanda["static_configs"] == [{"targets": ["redpanda:9644"]}]
    assert "prometheus" in jobs, "Prometheus scrapes itself too"

    # The broker recomputes lag every N seconds; scraping at any other pace either repeats
    # a stale value or misses one. Pin the two together.
    setting = re.search(
        r"\[consumer_group_lag_collection_interval_sec\]='(\d+)'", STREAM_SETUP.read_text()
    )
    assert setting, "ops/stream_setup.sh no longer sets the lag collection interval"
    assert redpanda["scrape_interval"] == f"{setting.group(1)}s"


def test_prometheus_datasource_is_provisioned_beside_questdb():
    datasources = {}
    for f in (PROVISIONING / "datasources").glob("*.yaml"):
        for ds in yaml.safe_load(f.read_text())["datasources"]:
            datasources[ds["uid"]] = ds
    prom = datasources["prometheus"]
    assert (prom["type"], prom["url"], prom["access"]) == (
        "prometheus",
        "http://prometheus:9090",
        "proxy",
    )
    assert prom["isDefault"] is False
    assert datasources["questdb"]["isDefault"] is True


def test_dashboard_has_the_four_stream_panels():
    dash = json.loads(DASHBOARD.read_text())
    assert dash["uid"] == "wraith-stream"
    titles = " | ".join(p["title"].lower() for p in _panels())
    for word in ("lag", "produce", "consume", "dead letter"):
        assert word in titles, f"no {word!r} panel in: {titles}"


def test_every_panel_draws_from_prometheus_and_says_what_it_means():
    for p in _panels():
        assert p["datasource"]["uid"] == "prometheus", p["title"]
        assert p["targets"], p["title"]
        assert all(t["datasource"]["uid"] == "prometheus" for t in p["targets"]), p["title"]
        assert p.get("description", "").strip(), f"{p['title']} has no description"


def test_every_queried_metric_exists_on_the_broker():
    known = set(_captured_names())
    for p in _panels():
        for t in p["targets"]:
            used = metric_names(t["expr"])
            assert used, f"{p['title']}: no metric in {t['expr']!r}"
            assert used <= known, f"{p['title']}: unknown metric(s) {sorted(used - known)}"
