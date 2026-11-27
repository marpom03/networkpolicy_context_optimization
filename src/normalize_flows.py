"""Normalize raw Hubble JSONL flows into a consistent network telemetry format.

Preserves diagnostic information without filtering or aggregating observations.

"""

import argparse
import json
from collections import Counter
from pathlib import Path


def parse_labels(labels):
    """Convert Cilium labels into a dictionary."""
    result = {}

    for label in labels or []:
        label = label.removeprefix("k8s:")

        if "=" in label:
            key, value = label.split("=", 1)
            result[key] = value

    return result


def normalize_endpoint(endpoint):
    """Normalize source or destination endpoint information."""
    endpoint = endpoint or {}

    workloads = endpoint.get("workloads") or []
    labels = parse_labels(endpoint.get("labels"))

    workload = workloads[0] if workloads else {}

    service = (
        workload.get("name")
        or labels.get("app.kubernetes.io/component")
        or labels.get("app.kubernetes.io/name")
        or endpoint.get("pod_name")
    )

    return {
        "service": service,
        "pod": endpoint.get("pod_name"),
        "namespace": endpoint.get("namespace"),
        "workload_kind": workload.get("kind"),
        "workloads": workloads,
        "endpoint_id": endpoint.get("ID"),
        "security_identity": endpoint.get("identity"),
        "labels": endpoint.get("labels", []),
        "cluster_name": endpoint.get("cluster_name"),
    }


def normalize_l4(l4):
    """Extract protocol and transport-layer information."""
    l4 = l4 or {}

    for protocol in ("TCP", "UDP", "SCTP"):
        if protocol in l4:
            details = l4[protocol] or {}

            return {
                "protocol": protocol,
                "source_port": details.get("source_port"),
                "destination_port": details.get("destination_port"),
                "tcp_flags": (details.get("flags") if protocol == "TCP" else None),
                "l4_details": details,
            }

    # Preserve unsupported or non-port-based protocols.
    return {
        "protocol": next(iter(l4), None),
        "source_port": None,
        "destination_port": None,
        "tcp_flags": None,
        "l4_details": l4,
    }


def normalize_flow(record, line_number):
    """Normalize a single Hubble flow."""
    flow = record["flow"]

    source = normalize_endpoint(flow.get("source"))
    destination = normalize_endpoint(flow.get("destination"))

    transport = normalize_l4(flow.get("l4"))

    return {
        "record_id": line_number,
        "timestamp": flow.get("time"),
        "source": source,
        "destination": destination,
        "protocol": transport["protocol"],
        "source_port": transport["source_port"],
        "destination_port": transport["destination_port"],
        "tcp_flags": transport["tcp_flags"],
        "l4_details": transport["l4_details"],
        "verdict": flow.get("verdict"),
        "drop_reason": flow.get("drop_reason_desc"),
        "traffic_direction": flow.get("traffic_direction"),
        "is_reply": flow.get("is_reply"),
        "event_type": flow.get("event_type"),
        "observation_point": flow.get("trace_observation_point"),
        "node_name": record.get("node_name") or flow.get("node_name"),
        "ip": flow.get("IP"),
        "interface": flow.get("interface"),
    }


def normalize_file(input_path, output_path):
    """Normalize all Hubble records from a JSONL file."""
    statistics: Counter[str] = Counter()

    with (
        input_path.open("r", encoding="utf-8") as source,
        output_path.open("w", encoding="utf-8") as destination,
    ):
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid JSON at line {line_number}") from error

            if not isinstance(record, dict):
                raise TypeError(f"Expected JSON object at line {line_number}")

            if "flow" not in record:
                raise ValueError(f"Missing flow object at line {line_number}")

            if not isinstance(record["flow"], dict):
                raise TypeError(f"Invalid flow object type at line {line_number}")

            normalized = normalize_flow(record, line_number)

            destination.write(json.dumps(normalized, ensure_ascii=False) + "\n")

            statistics["total"] += 1
            statistics[f"verdict:{normalized['verdict']}"] += 1

            if normalized["is_reply"] is True:
                statistics["replies"] += 1

            if normalized["protocol"] is None:
                statistics["missing_protocol"] += 1

    return statistics


def main():
    parser = argparse.ArgumentParser(
        description="Normalize Hubble JSONL network flows."
    )

    parser.add_argument(
        "input",
        type=Path,
        help="Path to raw Hubble JSONL file",
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSONL path",
    )

    args = parser.parse_args()

    input_path = args.input
    output_path = args.output or (input_path.parent / "normalized_flows.jsonl")

    if input_path.resolve() == output_path.resolve():
        parser.error("Input and output paths must differ.")

    if not input_path.is_file():
        parser.error(f"Input file not found: {input_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    statistics = normalize_file(input_path, output_path)

    print(f"Input:  {input_path}")
    print(f"Output: {output_path}")

    print("\nNormalization summary:")
    print(f"Total flows: {statistics['total']}")
    print(f"Replies: {statistics['replies']}")
    print(f"Missing protocol: {statistics['missing_protocol']}")

    print("\nVerdicts:")

    for key, value in sorted(statistics.items()):
        if key.startswith("verdict:"):
            print(f"  {key.removeprefix('verdict:')}: {value}")


if __name__ == "__main__":
    main()
