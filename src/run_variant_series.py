"""Run a controlled series of F3 NetworkPolicy experiments.

Applies each policy variant, invokes the experiment runner, and records
run metadata. Restores the Correct variant after completion or failure.
"""

import argparse
import json
import random
import re
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tcp_probes import ensure_probe_container

ROOT = Path(__file__).resolve().parent.parent
NAMESPACE = "otel-demo"

POLICY_DIR = ROOT / "networkpolicies" / "variants" / "f3"
RUNNER = ROOT / "src" / "run_experiment.py"
OUTPUT_DIR = ROOT / "infrastructure" / "data" / "series"

VARIANTS = ("correct", "missing", "excessive", "mixed")
POLICY_NAME = "f3-experiment"

EXPECTED_POLICIES = {
    "f3-experiment",
    "f3-allow-auxiliary-egress",
}

EXPERIMENT_ERRORS = (
    subprocess.SubprocessError,
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
)


def run_command(command, timeout=30):
    """Execute a command and require successful completion."""
    return subprocess.run(
        command,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=True,
    )


def verify_policy(path):
    """Verify that the active policy matches the selected manifest."""
    expected = run_command(
        [
            "kubectl",
            "create",
            "--dry-run=client",
            "-f",
            str(path),
            "-o",
            "json",
        ]
    )

    actual = run_command(
        [
            "kubectl",
            "get",
            "networkpolicy",
            POLICY_NAME,
            "-n",
            NAMESPACE,
            "-o",
            "json",
        ]
    )

    expected_spec = json.loads(expected.stdout)["spec"]
    actual_spec = json.loads(actual.stdout)["spec"]

    # Kubernetes may omit empty ingress/egress lists in API responses.
    for spec in (expected_spec, actual_spec):
        spec.setdefault("ingress", [])
        spec.setdefault("egress", [])

    if expected_spec != actual_spec:
        raise RuntimeError(f"Active NetworkPolicy does not match {path.name}")


def check_environment():
    """Verify cluster readiness and required NetworkPolicies."""
    print("Checking experiment environment...")

    run_command(["kubectl", "cluster-info"])
    run_command(["hubble", "status", "-P"], timeout=30)

    for deployment in (
        "recommendation",
        "product-catalog",
        "cart",
        "valkey-cart",
        "astronomy-db",
    ):
        run_command(
            [
                "kubectl",
                "rollout",
                "status",
                f"deployment/{deployment}",
                "-n",
                NAMESPACE,
                "--timeout=60s",
            ],
            timeout=70,
        )

    result = run_command(
        [
            "kubectl",
            "get",
            "networkpolicy",
            "-n",
            NAMESPACE,
            "-o",
            "json",
        ]
    )

    policies = json.loads(result.stdout)

    names = {item["metadata"]["name"] for item in policies.get("items", [])}

    if names != EXPECTED_POLICIES:
        raise RuntimeError(
            "Unexpected NetworkPolicies in namespace "
            f"{NAMESPACE}: {sorted(names)}. "
            f"Expected: {sorted(EXPECTED_POLICIES)}"
        )

    for variant in VARIANTS:
        path = POLICY_DIR / f"{variant}.yaml"

        if not path.is_file():
            raise FileNotFoundError(path)

    verify_policy(POLICY_DIR / "correct.yaml")

    print("Environment checks passed.")


def apply_variant(variant, settle_seconds):
    """Apply and verify a NetworkPolicy variant."""
    path = POLICY_DIR / f"{variant}.yaml"

    print(f"\nApplying variant: {variant}")

    result = run_command(["kubectl", "apply", "-f", str(path)])

    print(result.stdout.strip())

    verify_policy(path)

    print(f"Waiting {settle_seconds}s for policy propagation...")
    time.sleep(settle_seconds)


def execute_variant(variant, args, series_id, series_dir, repeat, seed):
    """Execute one experiment using the selected NetworkPolicy."""
    label = f"{series_id}_r{repeat:02d}_{variant}"

    command = [
        sys.executable,
        str(RUNNER),
        "--label",
        label,
        "--count",
        str(args.count),
        "--duration",
        str(args.duration),
        "--workers",
        str(args.workers),
        "--seed",
        str(seed),
        "--probes",
        "--probe-count",
        str(args.probe_count),
    ]

    print(f"Running experiment: repeat={repeat}, variant={variant}, seed={seed}")

    result = subprocess.run(
        command,
        text=True,
        capture_output=True,
        check=False,
    )

    log_path = series_dir / f"r{repeat:02d}_{variant}.log"

    log_path.write_text(
        result.stdout + "\n" + result.stderr,
        encoding="utf-8",
    )

    if result.stdout:
        print(result.stdout)

    if result.stderr:
        print(result.stderr, file=sys.stderr)

    if result.returncode != 0:
        raise RuntimeError(
            f"Experiment {variant} in repeat {repeat} failed "
            f"with exit code {result.returncode}. See {log_path}"
        )

    match = re.search(
        r'^\s*"run_dir":\s*"([^"]+)"',
        result.stdout,
        re.MULTILINE,
    )

    if match is None:
        raise RuntimeError(
            f"Cannot determine run directory for {variant} in repeat {repeat}"
        )

    run_dir = Path(match.group(1))
    metadata_path = run_dir / "metadata.json"

    if not metadata_path.is_file():
        raise RuntimeError(f"Missing experiment metadata: {metadata_path}")

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    return {
        "repeat": repeat,
        "seed": seed,
        "variant": variant,
        "run_id": metadata["run_id"],
        "run_dir": str(run_dir),
        "started_at": metadata["started_at"],
        "finished_at": metadata["finished_at"],
        "request_counts": metadata["request_counts"],
        "probe_results": metadata["probes"]["results"],
        "hubble": metadata["hubble"],
    }


def save_summary(path, summary):
    """Persist series metadata as formatted JSON."""
    path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def make_variant_orders(repeats, seed, strategy):
    """Generate deterministic variant orders for repeated experiments."""

    variants = list(VARIANTS)

    if strategy == "fixed":
        return [variants.copy() for _ in range(repeats)]

    rng = random.Random(seed)

    rng.shuffle(variants)

    orders = []

    for index in range(repeats):
        offset = index % len(variants)

        order = variants[offset:] + variants[:offset]

        orders.append(order)

    return orders


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Number of experimental repetitions",
    )

    parser.add_argument(
        "--order",
        choices=("fixed", "balanced"),
        default="balanced",
        help="Variant ordering strategy",
    )

    parser.add_argument(
        "--count",
        type=int,
        default=3,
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

    parser.add_argument(
        "--seed",
        type=int,
        default=42,
    )

    parser.add_argument(
        "--probe-count",
        type=int,
        default=3,
        help="TCP attempts per target",
    )

    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=5.0,
        help="Delay after applying a NetworkPolicy",
    )

    args = parser.parse_args()

    if (
        args.repeats < 1
        or args.count < 1
        or args.duration <= 0
        or args.workers < 1
        or args.probe_count < 1
        or args.settle_seconds < 0
    ):
        parser.error("Invalid experiment parameters")

    check_environment()

    probe_pod = ensure_probe_container()

    variant_orders = make_variant_orders(
        args.repeats,
        args.seed,
        args.order,
    )

    series_id = f"{datetime.now(UTC):%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"

    series_dir = OUTPUT_DIR / series_id
    series_dir.mkdir(parents=True, exist_ok=False)

    summary_path = series_dir / "summary.json"

    summary = {
        "series_id": series_id,
        "started_at": datetime.now(UTC).isoformat(),
        "finished_at": None,
        "status": "running",
        "namespace": NAMESPACE,
        "probe_pod": probe_pod,
        "parameters": {
            "repeats": args.repeats,
            "order": args.order,
            "count": args.count,
            "duration": args.duration,
            "workers": args.workers,
            "seed": args.seed,
            "probe_count": args.probe_count,
            "settle_seconds": args.settle_seconds,
        },
        "variant_orders": variant_orders,
        "runs": [],
        "error": None,
        "restore_error": None,
        "restored_correct": False,
    }

    save_summary(summary_path, summary)

    try:
        for repeat_index, order in enumerate(variant_orders):
            repeat = repeat_index + 1
            repeat_seed = args.seed + repeat_index

            print(f"\n{'=' * 60}")
            print(f"REPEAT {repeat}/{args.repeats}")
            print(f"Seed: {repeat_seed}")
            print(f"Variant order: {' -> '.join(order)}")
            print(f"{'=' * 60}")

            for variant in order:
                apply_variant(variant, args.settle_seconds)

                run = execute_variant(
                    variant,
                    args,
                    series_id,
                    series_dir,
                    repeat,
                    repeat_seed,
                )

                summary["runs"].append(run)
                save_summary(summary_path, summary)

        summary["status"] = "completed"

    except (*EXPERIMENT_ERRORS, KeyboardInterrupt) as error:
        summary["status"] = "failed"
        summary["error"] = f"{type(error).__name__}: {error}"

        print(
            f"\nSeries interrupted: {summary['error']}",
            file=sys.stderr,
        )

    finally:
        print("\nRestoring Correct NetworkPolicy...")

        try:
            apply_variant("correct", args.settle_seconds)

            summary["restored_correct"] = True

            print("Correct NetworkPolicy restored.")

        except EXPERIMENT_ERRORS as error:
            summary["restored_correct"] = False
            summary["status"] = "failed"
            summary["restore_error"] = f"{type(error).__name__}: {error}"

            print(
                f"WARNING: Failed to restore Correct: {summary['restore_error']}",
                file=sys.stderr,
            )

        summary["finished_at"] = datetime.now(UTC).isoformat()

        save_summary(summary_path, summary)

    print(f"\nSeries summary: {summary_path}")
    print(f"Status: {summary['status']}")

    if summary["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
