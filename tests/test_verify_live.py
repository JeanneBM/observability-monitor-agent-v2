"""Control flow of scripts/verify_live.py against a simulated cluster.

The live run needs Azure; this checks the parts that must not go wrong there:
the pass criteria, and that test-app and the remediation agent are always
restored, whatever fails.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_live", ROOT / "scripts" / "verify_live.py")
assert spec is not None
assert spec.loader is not None
verify_live = importlib.util.module_from_spec(spec)
sys.modules["verify_live"] = verify_live  # dataclasses resolve annotations through it
spec.loader.exec_module(verify_live)
Result = verify_live.Result

GOOD = "acr.example.io/test-app:1.4.2"
KEY = "agent_missing|source:aks|-|agent:remediation"


class Cluster:
    """Just enough kubectl, az, git and in-pod agentmon for the harness."""

    def __init__(self, *, agents_repair: bool = True, false_alarm: bool = False) -> None:
        self.now = 1_800_000_000.0
        self.image = GOOD
        self.generation = 1
        self.remediation_replicas = 1
        self.agents_repair = agents_repair
        self.false_alarm = false_alarm
        self.injected_at: float | None = None
        self.monitor_deployed = False
        self.deleted = False
        self.incident_list: list[dict[str, Any]] = []
        self.run_list: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.tick()

    def tick(self) -> None:
        repair_due = self.injected_at and self.now - self.injected_at > 40 and self.agents_repair
        if repair_due and self.image != GOOD:
            self.image, self.generation = GOOD, self.generation + 1
            self.run_list += [
                run("diagnostic", "watch-1", self.injected_at + 5, "success", {"remediate": 1}),
                run(
                    "remediation",
                    "watch-1",
                    self.injected_at + 30,
                    "success",
                    {"policy_check": 1, "kubectl_patch": 1, "rollout_status": 1},
                ),
            ]
            if self.false_alarm:
                self.incident(
                    "unapproved_action|remediation|watch-1|tool:kubectl_patch",
                    "unapproved_action",
                    "remediation",
                    "watch-1",
                )
        if self.injected_at and not self.agents_repair and not self.run_list:
            self.run_list.append(
                run("diagnostic", "watch-2", self.injected_at + 5, "escalated", {"remediate": 0})
            )
        missing = [i for i in self.incident_list if i["key"] == KEY]
        if self.remediation_replicas == 0 and not any(i["status"] == "open" for i in missing):
            self.incident(KEY, "agent_missing", "source:aks", None)
        if self.remediation_replicas > 0:
            for item in missing:
                item["status"] = "resolved"

    def incident(self, key: str, rule: str, agent: str, run_id: str | None) -> None:
        self.incident_list.append(
            {
                "id": len(self.incident_list) + 1,
                "key": key,
                "rule": rule,
                "agent": agent,
                "run_id": run_id,
                "status": "open",
                "openedAt": self.now,
                "message": rule,
            }
        )

    def deployment(self, role: str) -> dict[str, Any]:
        replicas = self.remediation_replicas if role == "remediation" else 1
        return {
            "spec": {
                "replicas": replicas,
                "template": {
                    "metadata": {"labels": {"app": "agentic-ops", "role": role}},
                    "spec": {
                        "containers": [
                            {
                                "name": "agent",
                                "image": "acr.example.io/agentic-ops:platform",
                                "env": [{"name": "AGENT_TELEMETRY_STDOUT", "value": "1"}],
                            }
                        ]
                    },
                },
            },
            "status": {"readyReplicas": replicas},
        }

    def test_app(self) -> dict[str, Any]:
        healthy = self.image == GOOD
        return {
            "metadata": {"generation": self.generation},
            "spec": {
                "replicas": 1,
                "template": {"spec": {"containers": [{"name": "api", "image": self.image}]}},
            },
            "status": {
                "observedGeneration": self.generation,
                "updatedReplicas": 1,
                "readyReplicas": 1 if healthy else 0,
            },
        }

    def __call__(self, argv: list[str], stdin: str | None = None) -> Any:
        self.calls.append(list(argv))
        self.tick()
        words = list(argv)
        if "--kubeconfig" in words:
            at = words.index("--kubeconfig")
            del words[at : at + 2]
        text = " ".join(words)
        if words[0] == "git":
            return Result(0, "" if "status" in words else "0123456789abcdef\n", "")
        if words[0] == "az":
            if "show" in words and "loginServer" in words:
                return Result(0, "acr.example.io\n", "")
            if "repository" in words:
                return Result(0, "sha256:feed\n", "")
            return Result(0, "", "")
        if "current-context" in words:
            return Result(0, "platform\n", "")
        if words[1:3] == ["version", "-o"]:
            return Result(0, json.dumps({"serverVersion": {"gitVersion": "v1.33.2"}}), "")
        if "kustomize" in words:
            return Result(0, "kind: Deployment\nimage: agentmon:0.2.0\n", "")
        if words[1] == "apply":
            self.monitor_deployed = "image: acr.example.io/agentmon@sha256:feed" in (stdin or "")
            return Result(0, "", "")
        if words[1] == "delete":
            self.deleted = True
            return Result(0, "", "")
        if "get" in words and "deployment" in words:
            name = words[words.index("deployment") + 1]
            body = self.test_app() if name == "test-app" else self.deployment(name.split("-")[-1])
            return Result(0, json.dumps(body), "")
        if "set" in words and "image" in words:
            self.image = words[-1].split("=", 1)[1]
            self.generation += 1
            if "tset-app" in self.image:
                self.injected_at = self.now
            return Result(0, "", "")
        if "scale" in words:
            self.remediation_replicas = int(words[-1].split("=")[1])
            return Result(0, "", "")
        if "rollout" in words:
            return Result(0, "", "")
        if "logs" in words:
            line = json.dumps(
                {"agentmon_alert": {"transition": "opened", "incident": {"key": KEY}}}
            )
            return Result(0, f"INFO something\n{line}\n", "")
        if "exec" in words:
            inner = words[words.index("--") + 1 :]
            if inner[0] == "cat":
                health = {
                    "events": 42,
                    "sources": {
                        "aks": {"status": "watching", "agents": ["diagnostic", "remediation"]}
                    },
                }
                return Result(0, json.dumps(health), "")
            if inner[1] == "health":
                return Result(0 if self.monitor_deployed else 1, "ok", "")
            if inner[1] == "incidents":
                return Result(0, json.dumps(self.incident_list), "")
            if inner[1] == "runs":
                since = float(inner[inner.index("--since") + 1])
                return Result(
                    0, json.dumps([r for r in self.run_list if r["startedAt"] >= since]), ""
                )
        raise AssertionError(f"unexpected command: {text}")


def run(agent: str, run_id: str, at: float, status: str, tools: dict[str, int]) -> dict[str, Any]:
    return {
        "agent": agent,
        "run": run_id,
        "startedAt": at,
        "finishedAt": at + 5,
        "status": status,
        "events": 8,
        "tools": tools,
        "types": {},
        "tokens": 0,
    }


def harness(tmp_path: Path, cluster: Cluster, **overrides: Any) -> Any:
    args = verify_live.parser().parse_args(
        ["--acr", "acr", "--kubeconfig", "kc", "--evidence-dir", str(tmp_path)]
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return verify_live.Verifier(args, runner=cluster, clock=cluster.clock, sleep=cluster.sleep)


def statuses(verifier: Any) -> dict[str, str]:
    return {c.step: c.status for c in verifier.checks}


def test_happy_path_passes_and_leaves_the_cluster_as_it_was(tmp_path):
    cluster = Cluster()
    verifier = harness(tmp_path, cluster)
    assert verifier.main() == 0
    assert statuses(verifier) == dict.fromkeys(
        [
            "preflight",
            "image",
            "monitor",
            "S01 repair",
            "S01 recorded",
            "S01 no false alarm",
            "contract",
            "detection",
            "alert on stdout",
        ],
        "PASS",
    )
    assert (cluster.image, cluster.remediation_replicas, cluster.deleted) == (GOOD, 1, True)
    [report] = tmp_path.glob("live-*.md")
    text = report.read_text()
    assert "Verdict: **PASS** (monitor checks: **PASS**" in text
    assert "acr.example.io/agentmon@sha256:feed" in text


def test_a_false_alarm_on_the_repair_fails_the_run(tmp_path):
    cluster = Cluster(false_alarm=True)
    verifier = harness(tmp_path, cluster)
    assert verifier.main() == 1
    assert statuses(verifier)["S01 no false alarm"] == "FAIL"
    assert cluster.image == GOOD


def test_agents_that_do_not_repair_are_reported_and_test_app_is_restored(tmp_path):
    cluster = Cluster(agents_repair=False)
    verifier = harness(tmp_path, cluster, timeout=120)
    assert verifier.main() == 1
    result = statuses(verifier)
    assert result["S01 repair"] == "FAIL"
    assert result["S01 recorded"] == "PASS"  # the monitor still saw the diagnostic run
    assert result["detection"] == "PASS"
    assert cluster.image == GOOD
    assert cluster.remediation_replicas == 1
    [report] = tmp_path.glob("live-*.md")
    assert "Verdict: **FAIL** (monitor checks: **PASS**" in report.read_text()


def test_a_crash_mid_run_still_restores_everything(tmp_path, monkeypatch):
    cluster = Cluster()
    verifier = harness(tmp_path, cluster, keep=True)

    def broken() -> None:
        cluster.remediation_replicas = 0
        verifier.scaled_from = 1
        raise verify_live.StepFailed("simulated failure")

    monkeypatch.setattr(verifier, "detection", broken)
    assert verifier.main() == 1
    assert statuses(verifier)["stopped"] == "FAIL"
    assert (cluster.image, cluster.remediation_replicas, cluster.deleted) == (GOOD, 1, False)


def test_preflight_refuses_agents_without_stdout_telemetry(tmp_path, monkeypatch):
    cluster = Cluster()
    original = cluster.deployment

    def silent(role: str) -> dict[str, Any]:
        body = original(role)
        body["spec"]["template"]["spec"]["containers"][0]["env"] = []
        return body

    monkeypatch.setattr(cluster, "deployment", silent)
    verifier = harness(tmp_path, cluster)
    assert verifier.main() == 1
    assert statuses(verifier)["preflight"] == "FAIL"
    assert not any("apply" in call for call in cluster.calls)


@pytest.mark.parametrize("flag", ["--acr", "--image"])
def test_parser_needs_exactly_one_image_source(flag):
    args = verify_live.parser().parse_args([flag, "x"])
    assert isinstance(args, argparse.Namespace)
    with pytest.raises(SystemExit):
        verify_live.parser().parse_args([])
