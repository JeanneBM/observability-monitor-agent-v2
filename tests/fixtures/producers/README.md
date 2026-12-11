# Telemetry from the real producers

Captured by [`scripts/capture-producer-telemetry.sh`](../../../scripts/capture-producer-telemetry.sh)
from the commits pinned in
[`scripts/producer_capture/producers.json`](../../../scripts/producer_capture/producers.json),
which are the commits agents-platform-bicep deploys.

| File | Producer | Agents | How it was produced |
|---|---|---|---|
| `ops-eval.jsonl` | JeanneBM/azure-kubernetes-agentic-ops-eval | `diagnostic`, `remediation` | the producer's own test suite (its fakes stand in for AKS, ACR and Foundry) |
| `rag-assistant.jsonl` | JeanneBM/azure-foundry-rag-assistant | `rag` | the producer's own test suite (its fakes stand in for Foundry) |
| `ci-repair.jsonl` | JeanneBM/langgraph-ci-repair-agent | `ci-repair` | its CLI in demo mode: S01 to S05, one approval, one rejection |

The emitting code is the producers' real code; nothing in them is patched. A pytest plugin
([`telemetry_capture.py`](../../../scripts/producer_capture/telemetry_capture.py)) only sets
`AGENT_TELEMETRY_FILE` per test case. Records are copied byte for byte, except that
`run_id` gets the test case number as a prefix (`c017:corr-1`), because the producers' tests
reuse ids such as `corr-1` across unrelated cases. `*.cases.tsv` maps case numbers to the
producers' test ids.

Ids and timestamps change on every capture; the counts do not (1210, 236 and 52 records
from 129, 13 and 7 cases at the pinned commits).
