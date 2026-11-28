"""Generate reproducible application traffic for F1-F3 scenarios."""

import random
import subprocess
import time
from datetime import UTC, datetime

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
            demo_pb2.ListRecommendationsRequest(
                user_id=user_id,
                product_ids=[],
            ),
            timeout=10,
        )
        print("Recommendations:", len(result.product_ids))

    elif scenario == "F2":
        result = stub.ListProducts(
            demo_pb2.Empty(),
            timeout=10,
        )
        print("Products:", len(result.products))

    else:
        result = stub.GetCart(
            demo_pb2.GetCartRequest(user_id=user_id),
            timeout=10,
        )
        print("Cart items:", len(result.items))
"""


def execute_request(scenario, user_id, planned_delay, start_monotonic):
    """Execute one application request at its scheduled time."""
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
            command,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )

        success = result.returncode == 0
        stdout = result.stdout.strip()
        stderr = result.stderr.strip()
        exit_code = result.returncode

    except subprocess.TimeoutExpired as error:
        success = False
        stdout = ""
        stderr = f"Timeout: {error}"
        exit_code = None

    return {
        "scenario": scenario,
        "user_id": user_id,
        "planned_delay_s": round(planned_delay, 3),
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_ms": round((time.monotonic() - began) * 1000),
        "success": success,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
    }


def make_schedule(count, duration, seed):
    """Generate reproducible application request scheduling offsets."""
    rng = random.Random(seed)
    jobs = []

    for scenario in ("F1", "F2", "F3"):
        for index in range(count):
            delay = rng.uniform(0, duration)
            user_id = f"npo-{scenario.lower()}-{index:03d}"

            jobs.append((scenario, user_id, delay))

    jobs.sort(key=lambda item: item[2])

    return jobs


def summarize_requests(results):
    """Summarize application request outcomes."""
    return {
        scenario: {
            "total": sum(record["scenario"] == scenario for record in results),
            "success": sum(
                record["scenario"] == scenario and record["success"]
                for record in results
            ),
        }
        for scenario in ("F1", "F2", "F3")
    }
