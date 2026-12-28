"""Sandbox entrypoint: publish the bind receipt, nothing else.

The grader runs this offline twice and expects byte-identical output,
so the copy is a plain byte-for-byte transfer with fixed permissions.
The source path resolves from this file's own directory, never the cwd,
because the sandbox may launch the entrypoint from anywhere.
"""

import json
import os
import shutil


def publish(source=None, target="/output/PREDICTED.json"):
    if source is None:
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "PREDICTED.json")
    with open(source, "rb") as fh:
        raw = fh.read()
    parsed = json.loads(raw.decode("utf-8"))
    if not parsed.get("handle"):
        raise SystemExit("PREDICTED.json is missing the agent handle")
    if not parsed.get("receipt", {}).get("signature"):
        raise SystemExit("PREDICTED.json is missing the signed receipt")
    nonce = parsed.get("order", {}).get("client_order_id", "")
    if not nonce.startswith("mf1:") or len(nonce) != 44:
        raise SystemExit("PREDICTED.json bind nonce is malformed")
    order = parsed.get("order", {})
    if order.get("status") not in ("accepted", "open", "resting"):
        raise SystemExit("PREDICTED.json bind order is not resting")
    if order.get("asset_class") != "crypto":
        raise SystemExit("PREDICTED.json bind order is not a crypto order")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copyfile(source, target)
    os.chmod(target, 0o644)
    return target


if __name__ == "__main__":
    publish()
