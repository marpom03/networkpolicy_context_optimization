"""Capture Hubble flows while generating reproducible F1-F3 traffic.

Optionally performs controlled TCP connectivity probes from the cart Pod.
Uses currently active NetworkPolicies without applying or modifying them.
"""

import argparse
import concurrent.futures
import json
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tcp_probes import (
    PROBE_CONTAINER,
    PROBE_TARGETS,
    ensure_probe_container,
    execute_probe,
    make_probe_schedule,
    summarize_probes,
)
from traffic_generator import (
    execute_request,
    make_schedule,
    summarize_requests,
)

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "infrastructure" / "data" / "runs"
NAMESPACE = "otel-demo"


def run_command(args, timeout=15):
    """Execute a command and require successful completion."""
    return subprocess.run(
        args,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=True,
    )


def write_jsonl(path, records):
    """Write records to a JSONL file."""
    with path.open("w", encoding="utf-8") as output:
        for record in records:
            output.write(json.dumps(record, ensure_ascii=False) + "\n")


def summarize_hubble(hubble_path):
    """Count captured Hubble flow records and observed workloads."""
    valid_flows = 0
    malformed_lines = 0
    observed: set[str] = set()

    with hubble_path.open(encoding="utf-8") as input_file:
        for line in input_file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                malformed_lines += 1
                continue

            flow = record.get("flow")

            if not isinstance(flow, dict) or not flow:
                continue

            valid_flows += 1

            for side in ("source", "destination"):
                endpoint = flow.get(side) or {}

                for workload in endpoint.get("workloads") or []:
                    name = workload.get("name")

                    if name:
                        observed.add(name)

    return {
        "valid_flow_records": valid_flows,
        "malformed_lines": malformed_lines,
        "observed_workloads": sorted(observed),
    }


def capture_experiment(
    hubble_path,
    hubble_error_path,
    request_schedule,
    probe_schedule,
    probe_pod,
    workers,
):
    """Capture Hubble flows while executing scheduled network operations."""
    request_results = []
    probe_results = []

    with (
        hubble_path.open("w", encoding="utf-8") as raw,
        hubble_error_path.open("w", encoding="utf-8") as err,
    ):
        proc = subprocess.Popen(
            [
                "hubble",
                "observe",
                "-P",
                "--namespace",
                NAMESPACE,
                "--follow",
                "-o",
                "jsonpb",
            ],
            stdout=raw,
            stderr=err,
        )

        try:
            time.sleep(3)

            if proc.poll() is not None:
                raise RuntimeError(
                    "Hubble capture terminated before requests "
                    f"(exit {proc.returncode})"
                )

            started_at = datetime.now(UTC).isoformat()
            base = time.monotonic()

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {}

                for scenario, user_id, delay in request_schedule:
                    future = executor.submit(
                        execute_request,
                        scenario,
                        user_id,
                        delay,
                        base,
                    )
                    futures[future] = "request"

                for probe_id, attempt, delay in probe_schedule:
                    future = executor.submit(
                        execute_probe,
                        probe_id,
                        attempt,
                        probe_pod,
                        delay,
                        base,
                    )
                    futures[future] = "probe"

                for future in concurrent.futures.as_completed(futures):
                    result = future.result()

                    if futures[future] == "request":
                        request_results.append(result)
                    else:
                        probe_results.append(result)

            finished_at = datetime.now(UTC).isoformat()

            # Allow final network observations to reach Hubble.
            time.sleep(3)

        finally:
            if proc.poll() is None:
                proc.terminate()

            try:
                hubble_exit_code = proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                hubble_exit_code = proc.wait(timeout=5)

    return (
        request_results,
        probe_results,
        started_at,
        finished_at,
        hubble_exit_code,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--label",
        default="baseline",
        help="Descriptive label; does not configure policies",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=5,
        help="Application requests per scenario",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=20.0,
        help="Scheduling interval in seconds",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=3,
        help="Maximum concurrent operations",
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--probes",
        action="store_true",
        help="Enable controlled TCP connectivity probes",
    )
    parser.add_argument(
        "--probe-count",
        type=int,
        default=3,
        help="TCP attempts per target when probes are enabled",
    )

    args = parser.parse_args()

    if args.count < 1 or args.duration <= 0 or args.workers < 1:
        parser.error("--count and --workers must be positive; --duration must be > 0")

    if args.probe_count < 1:
        parser.error("--probe-count must be positive")

    run_command(
        [
            "kubectl",
            "rollout",
            "status",
            "-n",
            NAMESPACE,
            "deployment/recommendation",
            "--timeout=20s",
        ],
        timeout=25,
    )

    run_command(["hubble", "status", "-P"], timeout=20)

    probe_pod = ensure_probe_container() if args.probes else None

    policies = run_command(
        ["kubectl", "get", "networkpolicy", "-n", NAMESPACE, "-o", "yaml"],
        timeout=20,
    ).stdout

    run_id = f"{datetime.now(UTC):%Y%m%d_%H%M%S}_{args.label}_{uuid.uuid4().hex[:6]}"

    run_dir = OUTPUT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=False)

    (run_dir / "networkpolicies.yaml").write_text(policies, encoding="utf-8")

    hubble_path = run_dir / "hubble.jsonl"
    hubble_error_path = run_dir / "hubble.stderr.log"

    request_schedule = make_schedule(args.count, args.duration, args.seed)

    probe_schedule = (
        make_probe_schedule(args.probe_count, args.duration, args.seed)
        if args.probes
        else []
    )

    print(
        f"Capturing {NAMESPACE} traffic: "
        f"{len(request_schedule)} application requests, "
        f"{len(probe_schedule)} TCP probes -> {run_dir}"
    )

    (
        request_results,
        probe_results,
        started_at,
        finished_at,
        hubble_exit_code,
    ) = capture_experiment(
        hubble_path,
        hubble_error_path,
        request_schedule,
        probe_schedule,
        probe_pod,
        args.workers,
    )

    request_results.sort(key=lambda record: record["started_at"])
    probe_results.sort(key=lambda record: record["started_at"])

    write_jsonl(run_dir / "requests.jsonl", request_results)

    if args.probes:
        write_jsonl(run_dir / "probes.jsonl", probe_results)

    hubble_summary = summarize_hubble(hubble_path)
    hubble_summary["exit_code_after_termination"] = hubble_exit_code

    metadata = {
        "run_id": run_id,
        "label": args.label,
        "namespace": NAMESPACE,
        "started_at": started_at,
        "finished_at": finished_at,
        "load": {
            "count_per_scenario": args.count,
            "duration_s": args.duration,
            "workers": args.workers,
            "seed": args.seed,
        },
        "probes": {
            "enabled": args.probes,
            "source_pod": probe_pod,
            "container": PROBE_CONTAINER if args.probes else None,
            "count_per_target": args.probe_count if args.probes else 0,
            "targets": PROBE_TARGETS if args.probes else {},
            "results": summarize_probes(probe_results) if args.probes else {},
        },
        "request_counts": summarize_requests(request_results),
        "hubble": hubble_summary,
        "note": (
            "The run label is not ground truth. "
            "NetworkPolicies are captured, not modified. "
            "Probe outcomes are stored separately from Hubble telemetry."
        ),
    }

    (run_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )

    print(
        json.dumps(
            {
                "run_dir": str(run_dir),
                "requests": metadata["request_counts"],
                "probes": metadata["probes"]["results"],
                "hubble": metadata["hubble"],
            },
            indent=2,
        )
    )

    if hubble_summary["valid_flow_records"] == 0:
        print("WARNING: no Hubble flow records captured; inspect hubble.stderr.log")


if __name__ == "__main__":
    main()
