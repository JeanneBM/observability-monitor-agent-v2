"""Merge per-test captures of one producer into a single fixture file.

Usage: python build_fixture.py CAPTURE_DIR OUT.jsonl

Each capture file holds the telemetry one test case of the producer emitted. The
records are copied unchanged, with one exception: ``run_id`` gets the case number
as a prefix ("c017:corr-1"). Producer test suites reuse ids such as "corr-1" in
many cases; without the prefix, runs of unrelated cases would merge into one.
A manifest (OUT.cases.tsv) maps each case number to the producer's test id.
"""

import json
import sys
from pathlib import Path


def main() -> None:
    folder, out = Path(sys.argv[1]), Path(sys.argv[2])
    files = sorted(p for p in folder.glob("*.jsonl") if p.stat().st_size)
    lines, cases = [], []
    for number, path in enumerate(files, 1):
        case = f"c{number:03d}"
        cases.append(f"{case}\t{path.stem}")
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            record["run_id"] = f"{case}:{record['run_id']}"
            lines.append(json.dumps(record, separators=(",", ":")))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out.with_suffix(".cases.tsv").write_text("\n".join(cases) + "\n", encoding="utf-8")
    print(f"{out}: {len(lines)} records from {len(files)} test case(s)")


if __name__ == "__main__":
    main()
