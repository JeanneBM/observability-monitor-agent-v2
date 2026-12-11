# CI and kind smoke for 0.2.0 — 2026-12-11

Verdict: **PASS**, commit `7e1c6f4` on branch `verification-readiness`.

## CI — [run 48798650653](https://github.com/JeanneBM/observability-monitor-agent-v2/actions/runs/48798650653)

All jobs passed: lint and `mypy --strict` (package and `scripts/verify_live.py`), tests on
Python 3.11, 3.12, 3.13 and 3.14 (including the producer conformance tests on telemetry from
the real agents), evaluation on 20 seeds, manifests (kubeconform) plus the live
kube-apiserver smoke, and the container image (UID 10001, read-only filesystem).

## Kind smoke — [run 48798653686](https://github.com/JeanneBM/observability-monitor-agent-v2/actions/runs/48798653686)

Image `agentmon:0.2.0` built from this commit, deployed with `kubectl apply -k
deploy/kubernetes` (Pod Security `restricted`, projected token, NetworkPolicy, the policy
for the real agents, `--alerts-stdout`). The fixture remediation agent now replays the exact
event shape of a successful run of the real AKS remediation agent: float timestamps, 64-hex
SHA-256 argument hashes, `policy_authorized` without a tool, `patch_accepted`.

Result, read from the monitor in the cluster:

```
['permission_violation|diagnostic|smoke-1|tool:kubectl_patch']
{'agents': ['diagnostic', 'remediation'], 'pods': 2, 'rejected': 0, 'status': 'watching', ...}
```

Exactly the injected violation; the remediation run (tool-less approval, patch, claim,
verification) produced no incident and no record was rejected. With 0.1.0 the same
remediation run would have been rejected in part and reported as a critical
`unapproved_action`.
