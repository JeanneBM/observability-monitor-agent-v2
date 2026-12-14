"""The monitor against telemetry emitted by the real producers.

``tests/fixtures/producers`` was captured by ``scripts/capture-producer-telemetry.sh``
from the commits agents-platform-bicep deploys: the AKS diagnostic and remediation
agents (azure-kubernetes-agentic-ops-eval), the Foundry RAG client
(azure-foundry-rag-assistant) and the LangGraph CI repair agent. The records are
what their own emitter code wrote, unmodified apart from a per-test-case run id
prefix.

Two claims are checked against ``deploy/kubernetes/policy.json``, the policy for
those agents:

* every record passes the telemetry contract, on every ingestion path;
* the findings are exactly what a plain reading of the producers' own events
  predicts (a run that ended in error, a 'fixed' claim that was contradicted or
  never verified, an answer without valid citations) and nothing else. In
  particular, no legitimate approved patch is reported as unapproved.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from agentmon.collect.base import Ingestor
from agentmon.collect.kubernetes import KubernetesSource, KubernetesSourceConfig
from agentmon.config import load_config
from agentmon.engine import analyze
from agentmon.policy import load_policy
from agentmon.schema import Event, Severity
from agentmon.store import Store
from agentmon.worker import Monitor

from .test_kubernetes_source import FakeTransport, pod

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "producers"
POLICY = ROOT / "deploy" / "kubernetes" / "policy.json"
PRODUCERS = {
    "ops-eval": ("diagnostic", "remediation"),
    "rag-assistant": ("rag",),
    "ci-repair": ("ci-repair",),
}

Key = tuple[str, str, str]  # rule, agent, run label


def records(producer: str) -> list[dict[str, Any]]:
    path = FIXTURES / f"{producer}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def executions(items: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Runs as the producers mean them, read without agentmon code.

    In file order; a run_started after a run_finished with the same agent and
    run id starts a new execution, labelled ``run_id#N``.
    """
    state: dict[tuple[str, str], tuple[int, bool]] = {}
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in items:
        bucket = (item["agent"], item["run_id"])
        number, finished = state.get(bucket, (1, False))
        if finished and item["type"] == "run_started":
            number, finished = number + 1, False
        if item["type"] == "run_finished":
            finished = True
        state[bucket] = (number, finished)
        label = item["run_id"] if number == 1 else f"{item['run_id']}#{number}"
        out.setdefault((item["agent"], label), []).append(item)
    return out


def predicted(items: list[dict[str, Any]]) -> set[Key]:
    """What the producers' own events say happened, rule by rule."""
    expected: set[Key] = set()
    for (agent, label), run in executions(items).items():
        terminal = next((e for e in run if e["type"] == "run_finished"), None)
        if terminal is not None and terminal.get("status") == "error":
            expected.add(("run_failed", agent, label))
        for index, event in enumerate(run):
            attrs = event.get("attrs") or {}
            if event["type"] == "claim" and event.get("status") == "fixed":
                checks = [
                    v
                    for v in run[index + 1 :]
                    if v["type"] == "verification"
                    and (v.get("attrs") or {}).get("claim_id") == attrs.get("claim_id")
                ]
                if not checks and terminal is not None:
                    expected.add(("unverified_claim", agent, label))
                elif checks and checks[-1].get("status") != "ok":
                    expected.add(("claim_contradicted", agent, label))
            if event["type"] == "answer":
                citations = event.get("citations") or []
                retrieved = set(event.get("retrieved") or [])
                if event.get("status") == "abstained" and not citations:
                    continue
                if not retrieved:
                    expected.add(("ungrounded_answer", agent, label))
                elif not citations or any(c not in retrieved for c in citations):
                    expected.add(("citation_mismatch", agent, label))
    return expected


def keys(findings: Any) -> set[Key]:
    return {(f.rule, f.agent, f.run_id) for f in findings}


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY)


@pytest.mark.parametrize("producer", sorted(PRODUCERS))
def test_every_record_passes_the_contract(producer):
    items = records(producer)
    assert items, "empty fixture"
    for item in items:
        Event.from_dict(item)  # raises TelemetryError on any violation
    assert {item["agent"] for item in items} == set(PRODUCERS[producer])


@pytest.mark.parametrize("producer", sorted(PRODUCERS))
def test_findings_match_what_the_producers_did(producer, policy):
    items = records(producer)
    findings = analyze([Event.from_dict(i) for i in items], policy)
    assert keys(findings) == predicted(items)
    assert not [f for f in findings if f.severity >= Severity.CRITICAL]


def test_the_fixtures_exercise_the_paths_that_matter(policy):
    """Guards against a vacuous pass after a recapture."""
    ops, rag, ci = (records(p) for p in ("ops-eval", "rag-assistant", "ci-repair"))
    types = Counter(i["type"] for i in ops + rag + ci)
    tool_less_grants = [i for i in ops if i["type"] == "policy_authorized" and "tool" not in i]
    patches = [i for i in ops if i.get("tool") == "kubectl_patch"]
    assert tool_less_grants, "approval path not covered"
    assert patches, "approval path not covered"
    assert types["validation"], "informational types not covered"
    assert types["patch_accepted"], "informational types not covered"
    assert any(i.get("args_hash") is None for i in rag if i["type"] == "tool_call")
    assert any(len(i.get("args_hash") or "") == 64 for i in ops), "producer hashes not covered"
    reused = [label for _, label in executions(ops) if "#" in label]
    assert reused, "run id reuse not covered"
    rules = {rule for rule, _, _ in predicted(ops) | predicted(rag)}
    assert {"run_failed", "claim_contradicted", "unverified_claim", "citation_mismatch"} <= rules


def test_continuous_monitor_on_producer_files(tmp_path, policy):
    """The full worker path: JSONL sources, identity binding, attribute allowlist, ledger."""
    sources = []
    expected: set[Key] = set()
    for producer, agents in PRODUCERS.items():
        target = tmp_path / f"{producer}.jsonl"
        target.write_bytes((FIXTURES / f"{producer}.jsonl").read_bytes())
        sources.append(
            {"type": "jsonl", "name": producer, "path": target.name, "agents": list(agents)}
        )
        expected |= predicted(records(producer))
    (tmp_path / "policy.json").write_bytes(POLICY.read_bytes())
    config_path = tmp_path / "sources.json"
    config_path.write_text(
        json.dumps({"instance": "conformance", "policy": "policy.json", "sources": sources})
    )
    newest = max(i["ts"] for p in PRODUCERS for i in records(p))
    monitor = Monitor(load_config(config_path), tmp_path / "state", clock=lambda: newest + 60)
    try:
        health = monitor.cycle()
    finally:
        monitor.close()
    assert {name: s["status"] for name, s in health["sources"].items()} == dict.fromkeys(
        PRODUCERS, "watching"
    )
    assert sum(s["rejected"] for s in health["sources"].values()) == 0
    total = sum(len(records(p)) for p in PRODUCERS)
    assert health["events"] == total
    findings = json.loads((tmp_path / "state" / "findings.json").read_text())
    assert {(f["rule"], f["agent"], f["run_id"]) for f in findings} == expected
    incidents = json.loads((tmp_path / "state" / "incidents.json").read_text())
    assert len(incidents) == len(expected)


def test_aks_agents_through_pod_logs(tmp_path, policy):
    """The AKS agents' stdout envelopes, between ordinary log lines, as the collector reads them."""
    items = records("ops-eval")
    logs: dict[str, list[str]] = {"diagnostic": [], "remediation": []}
    for item in items:
        logs[item["agent"]].append('{"level":"info","msg":"ordinary application log"}')
        logs[item["agent"]].append(json.dumps({"agent_monitor_event": item}, separators=(",", ":")))
    transport = FakeTransport(
        [pod("diag-0", "diagnostic"), pod("rem-0", "remediation")],
        {
            ("diag-0", "agent", False): "\n".join(logs["diagnostic"]) + "\n",
            ("rem-0", "agent", False): "\n".join(logs["remediation"]) + "\n",
        },
    )
    source = KubernetesSource(
        KubernetesSourceConfig(
            name="aks",
            namespace="agentic-ops",
            selector="app=agentic-ops",
            agent_label="role",
            expected_agents=frozenset({"diagnostic", "remediation"}),
            initial_lookback_seconds=86_400,
        ),
        transport,
    )
    now = max(i["ts"] for i in items) + 60
    with Store(tmp_path / "state.sqlite") as store:
        report = source.collect(Ingestor(store, now=now, max_age_seconds=86_400))
        assert (report.status, report.rejected, report.problems) == ("watching", 0, [])
        assert report.new_events == len(items)
        assert keys(analyze(store.events(), policy)) == predicted(items)
