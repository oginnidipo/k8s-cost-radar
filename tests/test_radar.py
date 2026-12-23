import json

import pytest
from click.testing import CliRunner

import k8s_cost_radar as radar


def make_pod(**overrides):
    fields = dict(
        namespace="prod", name="api-1", status="Running", cpu_request=0.5, cpu_limit=1.0,
        memory_request=1.0, memory_limit=2.0, monthly_cost=100.0, issues=[], recommendations=[],
    )
    fields.update(overrides)
    return radar.PodResourceInfo(**fields)


def run(*args):
    result = CliRunner().invoke(radar.cli, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.mark.parametrize("value,kind,expected", [
    ("250m", "cpu", 0.25),
    ("2", "cpu", 2.0),
    ("1.5", "cpu", 1.5),
    ("500000u", "cpu", 0.5),
    ("250000000n", "cpu", 0.25),
    ("1048576Ki", "memory", 1.0),
    ("512Mi", "memory", 0.5),
    ("2Gi", "memory", 2.0),
    ("1Ti", "memory", 1024.0),
    ("1073741824", "memory", 1.0),
    ("1G", "memory", 1e9 / 1024**3),
    ("500M", "memory", 5e8 / 1024**3),
    ("1000k", "memory", 1e6 / 1024**3),
    ("", "cpu", 0.0),
    (None, "memory", 0.0),
    ("5", "gpu", 0.0),
])
def test_parse_resource_value(value, kind, expected):
    assert radar.parse_resource_value(value, kind) == pytest.approx(expected)


def test_parse_resource_value_rejects_garbage():
    with pytest.raises(ValueError):
        radar.parse_resource_value("lots", "cpu")


def test_monthly_cost():
    assert radar.calculate_monthly_cost(2, 4, 0.05, 0.01) == pytest.approx(2 * 0.05 * 730 + 4 * 0.01 * 730)
    assert radar.calculate_monthly_cost(0, 0, 0.05, 0.01) == 0


def test_healthy_pod_has_no_findings():
    assert radar.detect_waste_and_recommendations(make_pod()) == ([], [], 0.0)


@pytest.mark.parametrize("status", ["Pending", "Error", "CrashLoopBackOff", "Failed"])
def test_unhealthy_status(status):
    issues, recommendations, _ = radar.detect_waste_and_recommendations(make_pod(status=status))
    assert issues == [f"Pod in unhealthy state: {status}"]
    assert len(recommendations) == 1


def test_no_requests_short_circuits():
    pod = make_pod(cpu_request=0.0, memory_request=0.0, cpu_limit=8.0, memory_limit=64.0)
    issues, _, savings = radar.detect_waste_and_recommendations(pod)
    assert issues == ["No resource requests set"]
    assert savings == 0.0


@pytest.mark.parametrize("overrides,issue", [
    ({"cpu_request": 0.0}, "No CPU request set"),
    ({"memory_request": 0.0}, "No memory request set"),
    ({"cpu_request": 2.0, "cpu_limit": 2.0}, "High CPU request: 2.00 cores"),
    ({"memory_request": 8.0, "memory_limit": 8.0}, "High memory request: 8.0GB"),
    ({"memory_limit": 5.0}, "Memory limit 5.0x higher than request"),
])
def test_waste_rules(overrides, issue):
    issues, _, _ = radar.detect_waste_and_recommendations(make_pod(**overrides))
    assert issues == [issue]


def test_cpu_limit_ratio_sets_savings_only_above_4x():
    assert radar.detect_waste_and_recommendations(make_pod(cpu_limit=2.0))[0] == []
    issues, _, savings = radar.detect_waste_and_recommendations(make_pod(cpu_limit=2.5))
    assert issues == ["CPU limit 5.0x higher than request"]
    assert savings == 25.0


def test_summaries():
    pods = [
        make_pod(cpu_limit=2.5, issues=["x"]),
        make_pod(namespace="dev", monthly_cost=10.0),
    ]
    namespaces = radar.calculate_namespace_summaries(pods, 0.048, 0.006)
    assert [n.namespace for n in namespaces] == ["prod", "dev"]
    cluster = radar.calculate_cluster_summary(pods, namespaces)
    assert (cluster.total_pods, cluster.total_namespaces) == (2, 2)
    assert cluster.monthly_cost == 110.0
    assert cluster.potential_savings == 25.0
    assert cluster.total_issues == 1


def test_seed_controls_mock_data():
    assert radar.generate_mock_data(0.048, 0.006, 7) == radar.generate_mock_data(0.048, 0.006, 7)
    assert radar.generate_mock_data(0.048, 0.006, 7) != radar.generate_mock_data(0.048, 0.006, 8)


@pytest.mark.parametrize("output", ["table", "json", "md"])
def test_seeded_demo_is_identical(output):
    args = ("demo", "--seed", "42", "--output", output)
    assert run(*args) == run(*args)


def test_json_output():
    data = json.loads(run("demo", "--seed", "1", "--output", "json"))
    assert set(data) == {"cluster_summary", "namespace_summaries", "pods"}
    assert data["cluster_summary"]["total_pods"] == len(data["pods"]) == 30
    assert sum(n["pod_count"] for n in data["namespace_summaries"]) == 30


def test_markdown_output():
    text = run("demo", "--seed", "1", "--output", "md")
    assert text.startswith("# Kubernetes Cost Radar Report\n")
    assert "## Namespace Cost Summary" in text
    assert "## Wasteful/Problematic Pods (" in text
    # Table rows must not be wrapped to the terminal width.
    assert all(line.endswith("|") for line in text.splitlines() if line.startswith("|"))


@pytest.mark.parametrize("command", ["summary", "wasteful"])
def test_cluster_commands_emit_clean_json(monkeypatch, command):
    pods = [make_pod(issues=["[bracketed] issue " + "long " * 40])]
    monkeypatch.setattr(radar, "scan_kubernetes_cluster", lambda *a: pods)
    data = json.loads(run(command, "--output", "json"))
    if command == "wasteful":
        assert data[0]["issues"] == pods[0].issues


def test_scan_and_empty_wasteful_emit_clean_json(monkeypatch):
    monkeypatch.setattr(radar, "scan_kubernetes_cluster", lambda *a: [make_pod()])
    assert json.loads(run("scan", "--output", "json"))["cluster_summary"]["total_pods"] == 1
    assert json.loads(run("wasteful", "--output", "json")) == []
