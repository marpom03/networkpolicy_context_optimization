"""Perform controlled TCP connectivity probes from the cart Pod."""

import json
import random
import subprocess
import time
from datetime import UTC, datetime

NAMESPACE = "otel-demo"

PROBE_CONTAINER = "npo-probe"
PROBE_IMAGE = "busybox:1.36"

PROBE_TARGETS = {
    "P1": {
        "service": "valkey-cart",
        "port": 6379,
        "requirement": "allowed",
    },
    "P2": {
        "service": "astronomy-db",
        "port": 5432,
        "requirement": "forbidden",
    },
}


def get_cart_pod():
    """Find the running cart Pod selected by the F3 NetworkPolicy."""
    result = subprocess.run(
        [
            "kubectl",
            "get",
            "pods",
            "-n",
            NAMESPACE,
            "-l",
            "app.kubernetes.io/component=cart",
            "-o",
            "json",
        ],
        text=True,
        capture_output=True,
        timeout=20,
        check=True,
    )

    pods = json.loads(result.stdout).get("items", [])

    running = [
        pod
        for pod in pods
        if pod.get("status", {}).get("phase") == "Running"
        and not pod.get("metadata", {}).get("deletionTimestamp")
    ]

    if len(running) != 1:
        raise RuntimeError(
            f"Expected exactly one running cart Pod, found {len(running)}"
        )

    return running[0]


def ensure_probe_container():
    """Prepare a diagnostic container sharing the cart Pod network."""
    pod = get_cart_pod()
    pod_name = pod["metadata"]["name"]

    containers = pod.get("spec", {}).get("ephemeralContainers", [])

    existing = any(container.get("name") == PROBE_CONTAINER for container in containers)

    if not existing:
        print(f"Creating diagnostic container in {pod_name}")

        subprocess.run(
            [
                "kubectl",
                "debug",
                "-n",
                NAMESPACE,
                f"pod/{pod_name}",
                f"--image={PROBE_IMAGE}",
                f"--container={PROBE_CONTAINER}",
                "--",
                "sleep",
                "86400",
            ],
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
    else:
        print(f"Reusing diagnostic container in {pod_name}")

    for _ in range(20):
        result = subprocess.run(
            [
                "kubectl",
                "exec",
                "-n",
                NAMESPACE,
                f"pod/{pod_name}",
                "-c",
                PROBE_CONTAINER,
                "--",
                "true",
            ],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

        if result.returncode == 0:
            return pod_name

        time.sleep(1)

    raise RuntimeError(
        f"Diagnostic container {PROBE_CONTAINER} is not ready in {pod_name}. "
        "If an earlier ephemeral container has terminated, recreate the cart "
        "Pod before running probes again."
    )


def execute_probe(probe_id, attempt, pod_name, planned_delay, start_monotonic):
    """Attempt a TCP connection from the cart Pod."""
    remaining = start_monotonic + planned_delay - time.monotonic()

    if remaining > 0:
        time.sleep(remaining)

    target = PROBE_TARGETS[probe_id]

    started = datetime.now(UTC).isoformat()
    began = time.monotonic()

    command = [
        "kubectl",
        "exec",
        "-n",
        NAMESPACE,
        f"pod/{pod_name}",
        "-c",
        PROBE_CONTAINER,
        "--",
        "nc",
        "-z",
        "-w",
        "3",
        str(target["service"]),
        str(target["port"]),
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )

        connected = result.returncode == 0
        stdout = result.stdout.strip()
        stderr = result.stderr.strip()
        exit_code = result.returncode

    except subprocess.TimeoutExpired as error:
        connected = False
        stdout = ""
        stderr = f"Timeout: {error}"
        exit_code = None

    return {
        "probe": probe_id,
        "attempt": attempt,
        "source_pod": pod_name,
        "source_service": "cart",
        "destination_service": target["service"],
        "destination_port": target["port"],
        "protocol": "TCP",
        "requirement": target["requirement"],
        "planned_delay_s": round(planned_delay, 3),
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_ms": round((time.monotonic() - began) * 1000),
        "connected": connected,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
    }


def make_probe_schedule(count, duration, seed):
    """Generate reproducible TCP probe scheduling offsets."""
    rng = random.Random(seed + 1)
    jobs = []

    for probe_id in PROBE_TARGETS:
        for attempt in range(1, count + 1):
            delay = rng.uniform(0, duration)
            jobs.append((probe_id, attempt, delay))

    jobs.sort(key=lambda item: item[2])

    return jobs


def summarize_probes(results):
    """Summarize TCP probe outcomes without assigning policy labels."""
    return {
        probe_id: {
            "total": sum(record["probe"] == probe_id for record in results),
            "connected": sum(
                record["probe"] == probe_id and record["connected"]
                for record in results
            ),
        }
        for probe_id in PROBE_TARGETS
    }
