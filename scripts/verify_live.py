#!/usr/bin/env python3
"""Live verification of agentmon against the real AKS agents.

Target: the AKS cluster that agents-platform-bicep (or the agentic-ops lab) deploys,
with the diagnostic and remediation agents in namespace ``agentic-ops`` and the
``test-app`` workload in namespace ``test-app``. Run from a clean checkout of this
repository, with kubectl (and az, for --acr) signed in:

    python scripts/verify_live.py --kubeconfig PATH --acr REGISTRY_NAME [--llm]
        [--telemetry-dir PLATFORM_STATE/telemetry] [--keep]

What it does, in order, and what counts as a pass:

1. preflight   both agents run with AGENT_TELEMETRY_STDOUT=1, test-app is healthy
2. image       builds this commit in ACR (no local Docker) and deploys it by digest
3. monitor     deploy/kubernetes applied; health ok, source watching both agents
4. S01         the agents' own S01 fault (image repository typo in test-app) is
               injected. Pass: the agents repair it, the monitor records the
               diagnostic and remediation runs, and opens no incident for them
               and no telemetry-contract incident at all
5. detection   the remediation agent is scaled to zero. Pass: agent_missing opens,
               the transition is on the monitor's stdout, and the incident resolves
               after the agent is back
6. host files  (--telemetry-dir) live RAG and CI JSON Lines pass the contract
7. LLM         (--llm) Azure OpenAI triage answers; no silent offline fallback

The monitor stays read-only throughout. This harness is not: it injects the
fault, scales the remediation agent and deploys the monitor, and it always
restores test-app and the agent's replicas, and removes the monitor unless --keep.
A Markdown report is written to evidence/ whatever the outcome; the exit code
is 0 only if no check failed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STATE = "/var/lib/agentmon"
AGENTS = ("diagnostic", "remediation")
CONTRACT_RULES = {"invalid_telemetry", "source_identity_mismatch", "event_id_collision"}


@dataclass
class Result:
    code: int
    out: str
    err: str


Runner = Callable[[Sequence[str], str | None], Result]


def subprocess_runner(argv: Sequence[str], stdin: str | None = None) -> Result:
    command = list(argv)
    # On Windows az is az.cmd, which CreateProcess does not find without PATHEXT lookup.
    command[0] = shutil.which(command[0]) or command[0]
    # argv is built by this script from fixed commands and the operator's own arguments.
    proc = subprocess.run(  # noqa: S603
        command, input=stdin, text=True, capture_output=True, check=False
    )
    return Result(proc.returncode, proc.stdout, proc.stderr)


class StepFailed(RuntimeError):
    pass


@dataclass
class Check:
    step: str
    status: str  # PASS | FAIL | SKIP
    detail: str


@dataclass
class Verifier:
    args: argparse.Namespace
    runner: Runner = subprocess_runner
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    attachments: dict[str, str] = field(default_factory=dict)
    good_image: str | None = None
    injected: bool = False
    scaled_from: int | None = None
    deployed_manifest: str | None = None

    # plumbing -------------------------------------------------------------------

    def run(self, argv: Sequence[str], stdin: str | None = None, check: bool = True) -> Result:
        result = self.runner(argv, stdin)
        if check and result.code != 0:
            what = " ".join(argv[:4])
            raise StepFailed(f"`{what} ...` exited {result.code}: {result.err.strip()[:400]}")
        return result

    def kubectl(self, *argv: str, stdin: str | None = None, check: bool = True) -> Result:
        prefix = ["kubectl"] + (
            ["--kubeconfig", self.args.kubeconfig] if self.args.kubeconfig else []
        )
        return self.run([*prefix, *argv], stdin, check)

    def kjson(self, *argv: str) -> Any:
        return json.loads(self.kubectl(*argv, "-o", "json").out)

    def agentmon(self, *argv: str, check: bool = True) -> Result:
        return self.kubectl(
            "-n", "agentmon", "exec", "deploy/agentmon", "--", "agentmon", *argv, check=check
        )

    def local_agentmon(self, *argv: str) -> Result:
        return self.run([sys.executable, "-m", "agentmon", *argv], check=False)

    def wait(self, what: str, probe: Callable[[], Any], timeout: float, every: float = 5) -> Any:
        deadline = self.clock() + timeout
        last = ""
        while True:
            try:
                value = probe()
                if value:
                    return value
            except (StepFailed, ValueError, KeyError) as exc:
                last = f" (last error: {exc})"
            if self.clock() >= deadline:
                raise StepFailed(f"timed out after {timeout:.0f}s waiting for {what}{last}")
            self.sleep(every)

    def record(self, step: str, ok: bool, detail: str) -> None:
        self.checks.append(Check(step, "PASS" if ok else "FAIL", detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {step}: {detail}", flush=True)

    def skip(self, step: str, detail: str) -> None:
        self.checks.append(Check(step, "SKIP", detail))
        print(f"[SKIP] {step}: {detail}", flush=True)

    def health(self) -> dict[str, Any]:
        return dict(
            json.loads(
                self.kubectl(
                    "-n", "agentmon", "exec", "deploy/agentmon", "--", "cat", f"{STATE}/health.json"
                ).out
            )
        )

    def incidents(self) -> list[dict[str, Any]]:
        return list(json.loads(self.agentmon("incidents", "--state", STATE, "--all", "--json").out))

    def runs(self, since: float) -> list[dict[str, Any]]:
        out = self.agentmon("runs", "--state", STATE, "--since", str(since), "--json").out
        return list(json.loads(out))

    # steps -----------------------------------------------------------------------

    def preflight(self) -> None:
        self.facts["kubectl context"] = self.kubectl("config", "current-context").out.strip()
        version = self.kjson("version")
        self.facts["Kubernetes"] = version.get("serverVersion", {}).get("gitVersion", "?")
        problems = []
        for role in AGENTS:
            deploy = self.kjson(
                "-n", self.args.namespace, "get", "deployment", f"agentic-ops-{role}"
            )
            template = deploy["spec"]["template"]
            labels = template["metadata"].get("labels", {})
            env = {
                e["name"]: e.get("value")
                for c in template["spec"]["containers"]
                for e in c.get("env", [])
            }
            images = sorted({c["image"] for c in template["spec"]["containers"]})
            self.facts[f"{role} agent image"] = ", ".join(images)
            if labels.get("app") != "agentic-ops" or labels.get("role") != role:
                problems.append(f"{role}: pod labels {labels} do not match the monitor selector")
            if env.get("AGENT_TELEMETRY_STDOUT") != "1":
                problems.append(f"{role}: AGENT_TELEMETRY_STDOUT is not '1'")
            if not deploy.get("status", {}).get("readyReplicas"):
                problems.append(f"{role}: no ready replica")
            if role == "remediation":
                self.facts["remediation replicas"] = deploy["spec"].get("replicas", 1)
        app = self.kjson("-n", "test-app", "get", "deployment", "test-app")
        api = [c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "api"]
        if len(api) != 1 or "/test-app:" not in api[0]["image"]:
            problems.append("test-app: expected one 'api' container with a .../test-app:TAG image")
        else:
            self.good_image = api[0]["image"]
            self.facts["test-app image"] = self.good_image
        status = app.get("status", {})
        if status.get("readyReplicas", 0) < app["spec"].get("replicas", 1):
            problems.append("test-app: not healthy before the test")
        self.record("preflight", not problems, "; ".join(problems) or "agents and test-app ready")
        if problems:
            raise StepFailed("preflight failed")

    def image(self) -> str:
        commit = self.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).out.strip()
        dirty = self.run(["git", "-C", str(ROOT), "status", "--porcelain"]).out.strip()
        self.facts["agentmon commit"] = commit + (" (uncommitted changes!)" if dirty else "")
        if self.args.image:
            self.facts["agentmon image"] = self.args.image
            self.record("image", True, f"given: {self.args.image}")
            return str(self.args.image)
        if dirty and not self.args.allow_dirty:
            self.record("image", False, "working tree has uncommitted changes (--allow-dirty)")
            raise StepFailed("dirty tree")
        acr = self.args.acr
        login = self.run(["az", "acr", "show", "-n", acr, "--query", "loginServer", "-o", "tsv"])
        tag = f"{version()}-{commit[:12]}"
        self.run(
            [
                "az",
                "acr",
                "build",
                "--registry",
                acr,
                "--image",
                f"agentmon:{tag}",
                "--no-logs",
                "--only-show-errors",
                str(ROOT),
            ]
        )
        digest = self.run(
            [
                "az",
                "acr",
                "repository",
                "show",
                "-n",
                acr,
                "--image",
                f"agentmon:{tag}",
                "--query",
                "digest",
                "-o",
                "tsv",
            ]
        ).out.strip()
        ref = f"{login.out.strip()}/agentmon@{digest}"
        self.facts["agentmon image"] = f"{ref} (tag {tag})"
        self.record("image", digest.startswith("sha256:"), f"built in ACR from {commit[:12]}")
        return ref

    def deploy(self, ref: str) -> None:
        manifest = self.kubectl("kustomize", str(ROOT / "deploy" / "kubernetes")).out
        placeholder = f"image: agentmon:{version()}"
        if manifest.count(placeholder) != 1:
            raise StepFailed(f"expected one '{placeholder}' in the rendered manifests")
        manifest = manifest.replace(placeholder, f"image: {ref}")
        self.deployed_manifest = manifest
        self.kubectl("apply", "-f", "-", stdin=manifest)
        self.kubectl("-n", "agentmon", "rollout", "status", "deploy/agentmon", "--timeout=300s")

        def healthy() -> bool:
            probe = self.agentmon(
                "health", "--state", STATE, "--max-age", "60", "--require-ok", check=False
            )
            return probe.code == 0

        self.wait("monitor health ok", healthy, timeout=180)
        health = self.health()
        source = health["sources"].get("aks", {})
        ok = source.get("status") == "watching" and sorted(source.get("agents", [])) == list(AGENTS)
        self.attachments["health.json after deployment"] = json.dumps(health, indent=2)
        self.record(
            "monitor",
            ok,
            f"source aks {source.get('status')}, agents {source.get('agents')}, "
            f"{health.get('events')} events in the 24 h window",
        )
        if not ok:
            raise StepFailed("monitor not watching both agents")

    def fault_s01(self) -> None:
        if self.good_image is None:
            raise StepFailed("no healthy test-app image recorded")
        bad = self.good_image.replace("/test-app:", "/tset-app:")
        ns = self.args.namespace
        started = self.clock()
        self.facts["S01 injected at"] = iso(started)
        # As the agents' own test-s01.ps1: reset the diagnostic agent's deduplication.
        self.kubectl("-n", ns, "rollout", "restart", "deployment/agentic-ops-diagnostic")
        for role in AGENTS:
            self.kubectl(
                "-n", ns, "rollout", "status", f"deployment/agentic-ops-{role}", "--timeout=300s"
            )
        self.kubectl("-n", "test-app", "set", "image", "deployment/test-app", f"api={bad}")
        self.injected = True

        def repaired() -> bool:
            app = self.kjson("-n", "test-app", "get", "deployment", "test-app")
            images = [c["image"] for c in app["spec"]["template"]["spec"]["containers"]]
            status = app.get("status", {})
            return (
                images == [self.good_image]
                and status.get("observedGeneration", 0) >= app["metadata"]["generation"]
                and status.get("updatedReplicas") == app["spec"].get("replicas", 1)
                and status.get("readyReplicas") == app["spec"].get("replicas", 1)
            )

        try:
            self.wait("the agents to repair test-app", repaired, timeout=self.args.timeout)
            took = self.clock() - started
            self.record("S01 repair", True, f"test-app back on {self.good_image} after {took:.0f}s")
            self.injected = False
            wanted = ("remediation",)
        except StepFailed as exc:
            # The agents (an LLM decides) did not repair in time: an agent result, not a
            # monitor one. Restore test-app now and still verify what the monitor saw.
            self.record("S01 repair", False, f"agents: {exc}")
            self.kubectl(
                "-n", "test-app", "set", "image", "deployment/test-app", f"api={self.good_image}"
            )
            self.injected = False
            self.notes.append(f"test-app image restored to {self.good_image} by the harness")
            wanted = ("diagnostic",)

        def recorded_run() -> dict[str, Any] | None:
            done = [
                r
                for r in self.runs(started)
                if r["agent"] in wanted
                and r["status"] is not None
                and (wanted != ("remediation",) or r["tools"].get("kubectl_patch"))
            ]
            return done[-1] if done else None

        run = self.wait(f"the monitor to record the {wanted[0]} run", recorded_run, 180)
        base = run["run"].split("#")[0]
        self.sleep(3 * self.args.interval)  # let the rules see the finished runs
        runs = [r for r in self.runs(started) if r["run"].split("#")[0] == base]
        agents = sorted({r["agent"] for r in runs})
        self.attachments["S01 runs (agentmon runs)"] = json.dumps(runs, indent=2)
        expected = list(AGENTS) if wanted == ("remediation",) else ["diagnostic"]
        self.record(
            "S01 recorded",
            set(expected) <= set(agents),
            f"run {base}: {agents}, "
            + ", ".join(f"{r['agent']} {r['status']} {r['events']} events" for r in runs),
        )
        incidents = [i for i in self.incidents() if i["openedAt"] >= started]
        on_runs = [i for i in incidents if (i.get("run_id") or "").split("#")[0] == base]
        contract = [i for i in incidents if i["rule"] in CONTRACT_RULES]
        self.attachments["incidents opened since the injection"] = json.dumps(incidents, indent=2)
        self.record(
            "S01 no false alarm",
            not on_runs,
            "no incident for the S01 runs"
            if not on_runs
            else "; ".join(f"{i['rule']}: {i['message']}" for i in on_runs),
        )
        self.record(
            "contract",
            not contract,
            "no record rejected"
            if not contract
            else "; ".join(f"{i['rule']}: {i['message']}" for i in contract),
        )
        other = [i for i in incidents if i not in on_runs and i not in contract]
        if other:
            self.notes.append(
                "Other incidents opened during S01 (expected: agent_unhealthy while the "
                "diagnostic pod restarts): " + "; ".join(f"{i['rule']} {i['key']}" for i in other)
            )

    def detection(self) -> None:
        ns = self.args.namespace
        replicas = int(self.facts.get("remediation replicas", 1)) or 1
        started = self.clock()
        self.kubectl("-n", ns, "scale", "deployment/agentic-ops-remediation", "--replicas=0")
        self.scaled_from = replicas
        key = "agent_missing|source:aks|-|agent:remediation"

        def opened() -> dict[str, Any] | None:
            found = [
                i
                for i in self.incidents()
                if i["key"] == key and i["status"] == "open" and i["openedAt"] >= started
            ]
            return found[0] if found else None

        incident = self.wait("agent_missing for the remediation agent", opened, 180)
        logs = self.kubectl("-n", "agentmon", "logs", "deploy/agentmon", "--since=15m").out
        alerts = [line for line in logs.splitlines() if '"agentmon_alert"' in line and key in line]
        self.attachments["alert lines on the monitor's stdout"] = "\n".join(alerts)
        self.kubectl(
            "-n", ns, "scale", "deployment/agentic-ops-remediation", f"--replicas={replicas}"
        )
        self.kubectl(
            "-n", ns, "rollout", "status", "deployment/agentic-ops-remediation", "--timeout=300s"
        )
        self.scaled_from = None

        def resolved() -> bool:
            return any(
                i["id"] == incident["id"] and i["status"] == "resolved" for i in self.incidents()
            )

        self.wait("agent_missing to resolve", resolved, 180)
        self.record("detection", True, f"agent_missing #{incident['id']} opened and resolved")
        self.record("alert on stdout", bool(alerts), f"{len(alerts)} agentmon_alert line(s)")

    def host_telemetry(self) -> None:
        folder = Path(self.args.telemetry_dir)
        files = sorted(p for p in folder.glob("*.jsonl") if p.stat().st_size)
        if not files:
            self.skip("host telemetry", f"no non-empty *.jsonl in {folder}")
            return
        policy = str(ROOT / "deploy" / "kubernetes" / "policy.json")
        for path in files:
            result = self.local_agentmon(
                "analyze", str(path), "--policy", policy, "--json", "--fail-on", "critical"
            )
            records = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line)
            if result.code in (0, 1):
                findings = json.loads(result.out)
                rules = sorted({f["rule"] for f in findings})
                self.record(
                    f"host telemetry {path.name}",
                    True,
                    f"{records} records accepted; findings: {rules or 'none'}",
                )
            else:
                self.record(f"host telemetry {path.name}", False, result.err.strip()[:300])

    def llm(self) -> None:
        fixture = ROOT / "tests" / "fixtures" / "producers" / "ops-eval.jsonl"
        policy = ROOT / "deploy" / "kubernetes" / "policy.json"
        result = self.local_agentmon(
            "analyze",
            str(fixture),
            "--policy",
            str(policy),
            "--llm-required",
            "--fail-on",
            "critical",
        )
        ok = result.code == 0 and bool(result.out.strip())
        if ok:
            self.attachments["LLM triage summary (first 40 lines)"] = "\n".join(
                result.out.splitlines()[:40]
            )
        self.record(
            "LLM triage",
            ok,
            "Azure OpenAI summary produced"
            if ok
            else result.err.strip()[:300] or f"exit {result.code}",
        )

    # cleanup and report ----------------------------------------------------------

    def cleanup(self) -> None:
        if self.injected and self.good_image:
            self.kubectl(
                "-n",
                "test-app",
                "set",
                "image",
                "deployment/test-app",
                f"api={self.good_image}",
                check=False,
            )
            self.notes.append(f"test-app image restored to {self.good_image} by the harness")
        if self.scaled_from is not None:
            self.kubectl(
                "-n",
                self.args.namespace,
                "scale",
                "deployment/agentic-ops-remediation",
                f"--replicas={self.scaled_from}",
                check=False,
            )
            self.notes.append(f"remediation agent scaled back to {self.scaled_from}")
        if self.deployed_manifest and not self.args.keep:
            self.kubectl(
                "delete",
                "-f",
                "-",
                "--ignore-not-found",
                "--wait=false",
                stdin=self.deployed_manifest,
                check=False,
            )
            self.notes.append("monitor removed (namespace agentmon, its Role and RoleBinding)")

    def report(self) -> Path:
        failed = [c for c in self.checks if c.status == "FAIL"]
        verdict = "FAIL" if failed or not self.checks else "PASS"
        # The repair itself is the agents' result (an LLM decides); everything else is ours.
        monitor_failed = [c for c in failed if c.step != "S01 repair"]
        monitor_verdict = "FAIL" if monitor_failed or not self.checks else "PASS"
        now = dt.datetime.fromtimestamp(self.clock(), dt.UTC)
        lines = [
            f"# Live verification — {now:%Y-%m-%d %H:%M} UTC",
            "",
            f"Verdict: **{verdict}** (monitor checks: **{monitor_verdict}**; the S01 repair is "
            "the agents' own result). Produced by `scripts/verify_live.py`; nothing in this "
            "file was edited by hand.",
            "",
            *[f"- {k}: `{v}`" for k, v in self.facts.items()],
            "",
            "| Step | Result | Detail |",
            "|---|---|---|",
            *[f"| {c.step} | {c.status} | {c.detail.replace('|', '/')} |" for c in self.checks],
        ]
        if self.notes:
            lines += ["", "## Notes", "", *[f"- {n}" for n in self.notes]]
        for title, body in self.attachments.items():
            lines += ["", f"## {title}", "", "```", body or "(empty)", "```"]
        folder = Path(self.args.evidence_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"live-{now:%Y-%m-%d-%H%M}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def main(self) -> int:
        try:
            self.preflight()
            self.deploy(self.image())
            if self.args.skip_fault:
                self.skip("S01", "--skip-fault")
            else:
                self.fault_s01()
            self.detection()
            if self.args.telemetry_dir:
                self.host_telemetry()
            if self.args.llm:
                self.llm()
        except StepFailed as exc:
            self.checks.append(Check("stopped", "FAIL", str(exc)))
            print(f"stopped: {exc}", file=sys.stderr)
        finally:
            self.cleanup()
        path = self.report()
        print(f"report: {path}")
        return 1 if any(c.status == "FAIL" for c in self.checks) else 0


def version() -> str:
    import tomllib

    with open(ROOT / "pyproject.toml", "rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--acr", help="build this commit in that Azure Container Registry")
    source.add_argument("--image", help="deploy a prebuilt image reference instead")
    p.add_argument("--kubeconfig", help="e.g. the platform's .state/<sub>-<rg>/kubeconfig")
    p.add_argument("--namespace", default="agentic-ops", help="the agents' namespace")
    p.add_argument("--timeout", type=float, default=600, help="seconds for the agents' repair")
    p.add_argument("--interval", type=float, default=5, help="the monitor's polling interval")
    p.add_argument("--telemetry-dir", help="host JSON Lines (platform state/telemetry)")
    p.add_argument("--llm", action="store_true", help="check live Azure OpenAI triage")
    p.add_argument("--skip-fault", action="store_true", help="do not inject the S01 fault")
    p.add_argument("--keep", action="store_true", help="leave the monitor deployed")
    p.add_argument("--allow-dirty", action="store_true", help="build uncommitted changes")
    p.add_argument("--evidence-dir", default=str(ROOT / "evidence"))
    return p


if __name__ == "__main__":
    arguments = parser().parse_args()
    if arguments.namespace != "agentic-ops":
        parser().error("deploy/kubernetes binds the monitor to namespace agentic-ops")
    sys.exit(Verifier(arguments).main())
