"""Capture application-wide Hubble flows while generating reproducible F1-F3 traffic.

Runs with the CURRENT NetworkPolicies; does not apply or change policies.
"""

import argparse
import concurrent.futures
import json
import random
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "infrastructure" / "data" / "runs"
NAMESPACE = "otel-demo"

REQUEST_SCRIPT = """
import grpc
import demo_pb2
import demo_pb2_grpc
import sys

scenario, user_id = sys.argv[1], sys.argv[2]
targets = {
    "F1": ("recommendation:8080", demo_pb2_grpc.RecommendationServiceStub),
    "F2": ("product-catalog:8080", demo_pb2_grpc.ProductCatalogServiceStub),
    "F3": ("cart:8080", demo_pb2_grpc.CartServiceStub),
}
address, stub_class = targets[scenario]
with grpc.insecure_channel(address) as channel:
    stub = stub_class(channel)
    if scenario == "F1":
        result = stub.ListRecommendations(
            demo_pb2.ListRecommendationsRequest(user_id=user_id, product_ids=[]), timeout=10
        )
        print("Recommendations:", len(result.product_ids))
    elif scenario == "F2":
        result = stub.ListProducts(demo_pb2.Empty(), timeout=10)
        print("Products:", len(result.products))
    else:
        result = stub.GetCart(demo_pb2.GetCartRequest(user_id=user_id), timeout=10)
        print("Cart items:", len(result.items))
"""


def run_command(args, timeout=15):
    return subprocess.run(
        args, text=True, capture_output=True, timeout=timeout, check=True
    )


def execute_request(scenario, user_id, planned_delay, start_monotonic):
    remaining = start_monotonic + planned_delay - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)
    started = datetime.now(UTC).isoformat()
    began = time.monotonic()
    command = [
        "kubectl",
        "exec",
        "-n",
        NAMESPACE,
        "deploy/recommendation",
        "--",
        "/venv/bin/python",
        "-c",
        REQUEST_SCRIPT,
        scenario,
        user_id,
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=25, check=False
        )
        status = result.returncode == 0
        stdout, stderr = result.stdout.strip(), result.stderr.strip()
        exit_code = result.returncode
    except subprocess.TimeoutExpired as exc:
        status, stdout, stderr, exit_code = False, "", f"Timeout: {exc}", None
    return {
        "scenario": scenario,
        "user_id": user_id,
        "planned_delay_s": round(planned_delay, 3),
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_ms": round((time.monotonic() - began) * 1000),
        "success": status,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
    }


def make_schedule(count, duration, seed):
    rng = random.Random(seed)
    jobs = []
    for scenario in ("F1", "F2", "F3"):
        for index in range(count):
            delay = rng.uniform(0, duration)
            user_id = f"npo-{scenario.lower()}-{index:03d}"
            jobs.append((scenario, user_id, delay))
    jobs.sort(key=lambda item: item[2])
    return jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--label",
        default="baseline",
        help="Descriptive label; does not configure policies",
    )
    parser.add_argument("--count", type=int, default=5, help="Requests per scenario")
    parser.add_argument(
        "--duration", type=float, default=20.0, help="Scheduling interval in seconds"
    )
    parser.add_argument(
        "--workers", type=int, default=3, help="Maximum concurrent requests"
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.count < 1 or args.duration <= 0 or args.workers < 1:
        parser.error("--count and --workers must be positive; --duration must be > 0")

    # Fail early if services are not reachable; do not mislabel broken captures.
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
    policies = run_command(
        ["kubectl", "get", "networkpolicy", "-n", NAMESPACE, "-o", "yaml"], timeout=20
    ).stdout

    run_id = f"{datetime.now(UTC):%Y%m%d_%H%M%S}_{args.label}_{uuid.uuid4().hex[:6]}"
    run_dir = OUTPUT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "networkpolicies.yaml").write_text(policies, encoding="utf-8")
    hubble_path = run_dir / "hubble.jsonl"
    hubble_error_path = run_dir / "hubble.stderr.log"
    schedule = make_schedule(args.count, args.duration, args.seed)
    results = []
    started_at = None
    finished_at = None
    hubble_exit_code = None

    print(
        f"Capturing {NAMESPACE} traffic; {len(schedule)} scheduled requests -> {run_dir}"
    )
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
                    f"Hubble capture terminated before requests (exit {proc.returncode})"
                )
            started_at = datetime.now(UTC).isoformat()
            base = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=args.workers
            ) as executor:
                futures = [
                    executor.submit(execute_request, s, u, d, base)
                    for s, u, d in schedule
                ]
                for future in concurrent.futures.as_completed(futures):
                    results.append(future.result())
            finished_at = datetime.now(UTC).isoformat()
            time.sleep(3)
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                hubble_exit_code = proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                hubble_exit_code = proc.wait(timeout=5)

    results.sort(key=lambda item: item["started_at"])
    with (run_dir / "requests.jsonl").open("w", encoding="utf-8") as output:
        for entry in results:
            output.write(json.dumps(entry, ensure_ascii=False) + "\n")

    valid_flows = 0
    malformed_lines = 0
    observed = set()
    with hubble_path.open(encoding="utf-8") as input_file:
        for line in input_file:
            try:
                record = json.loads(line)
                flow = record.get("flow")
                if not flow:
                    continue
                valid_flows += 1
                for side in ("source", "destination"):
                    endpoint = flow.get(side) or {}
                    for workload in endpoint.get("workloads") or []:
                        observed.add(workload.get("name"))
            except json.JSONDecodeError:
                malformed_lines += 1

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
        "request_counts": {
            scenario: {
                "total": sum(r["scenario"] == scenario for r in results),
                "success": sum(
                    r["scenario"] == scenario and r["success"] for r in results
                ),
            }
            for scenario in ("F1", "F2", "F3")
        },
        "hubble": {
            "valid_flow_records": valid_flows,
            "malformed_lines": malformed_lines,
            "exit_code_after_termination": hubble_exit_code,
            "observed_workloads": sorted(x for x in observed if x),
        },
        "note": "This label is not ground truth. NetworkPolicies are captured, not modified.",
    }
    (run_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "run_dir": str(run_dir),
                "requests": metadata["request_counts"],
                "hubble": metadata["hubble"],
            },
            indent=2,
        )
    )
    if valid_flows == 0:
        print("WARNING: no Hubble flow records captured; inspect hubble.stderr.log")


if __name__ == "__main__":
    main()
