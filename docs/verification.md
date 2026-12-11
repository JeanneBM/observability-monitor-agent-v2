# Verification

Three layers, each with its own evidence. The first two run without Azure; the third is
the proof that the monitor works next to the real agents.

| Layer | What it shows | How | Evidence |
|---|---|---|---|
| Offline | rules are exact; the contract accepts what the real producers emit; findings match what they did | CI: `pytest` (incl. [producer conformance](../tests/test_producer_conformance.py)), `agentmon eval --seeds 20`; weekly [re-capture from the pinned producers](../.github/workflows/producers.yml) | CI runs |
| Cluster | manifests, RBAC, both transports, Pod Security `restricted`, real pod logs | CI `kubernetes` job (kube-apiserver + etcd), weekly [kind smoke](../.github/workflows/kind-smoke.yml) replaying the remediation agent's real event shape | [evidence/kubernetes-smoke-2026-11-12.md](../evidence/kubernetes-smoke-2026-11-12.md), CI runs |
| Live | the monitor deployed in AKS next to the real diagnostic and remediation agents, through a real incident they repair themselves | [`scripts/verify_live.py`](../scripts/verify_live.py) | `evidence/live-*.md` |

## Live verification

### What it checks

| Step | Pass when |
|---|---|
| preflight | both agents run with `AGENT_TELEMETRY_STDOUT=1` and the labels the monitor selects on; `test-app` is healthy |
| image | this commit is built in ACR (`az acr build`, no local Docker) and deployed **by digest** |
| monitor | `deploy/kubernetes` applied unchanged except the image; health `ok`; source `aks` watching `diagnostic` and `remediation` |
| S01 repair | the agents' own S01 fault (image repository typo `tset-app` in `test-app`) is repaired by the agents. This is the agents' result, reported separately from the monitor's |
| S01 recorded | the monitor recorded the diagnostic and the remediation run of that incident (`agentmon runs`) |
| S01 no false alarm | no incident for those runs: the approved patch, the claim and its verification are all consistent |
| contract | no `invalid_telemetry`, `source_identity_mismatch` or `event_id_collision` since the injection |
| detection | with the remediation agent scaled to zero, `agent_missing` opens, and resolves after it is back |
| alert on stdout | that transition is on the monitor's stdout as `{"agentmon_alert": ...}`, where Container Insights collects it |
| host telemetry | (`--telemetry-dir`) the platform's live RAG and CI JSON Lines pass the contract |
| LLM triage | (`--llm`) Azure OpenAI produces the triage summary with Entra ID; `--llm-required` turns off the silent fallback |

The monitor itself stays read-only. The harness is not: it injects the fault, scales the
remediation agent and deploys the monitor. It always restores `test-app` and the agent's
replicas, removes the monitor unless `--keep`, and writes the report whatever the outcome.

### Run it

Prerequisites: the platform is up (`./up.ps1 -Yes` in agents-platform-bicep), Python 3.11+,
kubectl, Azure CLI signed in (`az login`), a clean checkout of the commit to verify.

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e '.[llm]'

STATE=../agents-platform-bicep/.state/<subscription>-<resource-group>
ACR=$(az acr list -g rg-agents-test --query '[0].name' -o tsv)
export AZURE_OPENAI_ENDPOINT=<the platform's openAiEndpoint>      # only for --llm
export AZURE_OPENAI_DEPLOYMENT=<the platform's chatDeployment>    # only for --llm

python scripts/verify_live.py --kubeconfig "$STATE/kubeconfig" --acr "$ACR" \
    --telemetry-dir "$STATE/telemetry" --llm
```

It takes about 10 to 15 minutes (ACR build, one repair by the agents, two resolve cycles).
The report lands in `evidence/live-<date>-<time>.md`; commit it as it is. The exit code is 0
only if every check passed. The report gives the monitor's verdict separately: if the
agents escalate instead of repairing (their LLM decides), `S01 repair` fails but the
monitor's checks still run on the diagnostic run they produced.

The platform's own collector (the first Agent Monitor, on the platform host) keeps running
and is not affected; the two read the same pod logs independently.

### When a check fails

| Check | Look at |
|---|---|
| preflight | `kubectl -n agentic-ops get deploy -o yaml`: labels `app=agentic-ops`, `role=...`, env `AGENT_TELEMETRY_STDOUT` |
| monitor | `kubectl -n agentmon logs deploy/agentmon`, `kubectl -n agentmon exec deploy/agentmon -- cat /var/lib/agentmon/health.json` (rerun with `--keep`) |
| S01 recorded | `agentmon runs --state /var/lib/agentmon` in the pod; the agents' logs for `agent_monitor_event` lines |
| S01 no false alarm, contract | the incident in the report: either the monitor is wrong (add the case to the producer fixtures and fix it) or the agent did something its policy does not allow |

### Container Insights

With Container Insights on the cluster, alerts are queryable in Log Analytics:

```kusto
ContainerLogV2
| where PodNamespace == "agentmon" and LogMessage has "agentmon_alert"
| project TimeGenerated, alert = parse_json(tostring(LogMessage)).agentmon_alert
| project TimeGenerated, transition = alert.transition, severity = alert.incident.severity,
          rule = alert.incident.rule, key = alert.incident.key
```

## Release

Tag a version that matches `pyproject.toml`; the [release workflow](../.github/workflows/release.yml)
re-runs lint, the tests and the evaluation on the tagged commit, then publishes
`ghcr.io/jeannebm/agentmon:<version>` with SBOM and provenance attestations:

```bash
git tag v0.2.0 && git push origin v0.2.0
gh attestation verify oci://ghcr.io/jeannebm/agentmon:0.2.0 --owner JeanneBM
```

GitHub creates the package as private on first publish; make it public in the package
settings, or keep deploying through ACR as `verify_live.py` does.
