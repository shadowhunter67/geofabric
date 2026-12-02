"""Verify every file of a partitioned pack on its pinned data host: ranged HEAD/GET (206, Content-Range, no Content-Encoding), CORS, Parquet magic, SHA-256 of the served bytes.

Usage: python data/scripts/verify_pilot_host.py [--pack-dir data/public-pilot] [--origin URL] [--wait SECONDS] [--json FILE]
"""
import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / "data/scripts"))
from verify_range_host import check_file, request

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--pack-dir", type=Path, default=root / "data/public-pilot")
ap.add_argument("--origin", default="https://shadowhunter67.github.io")
ap.add_argument("--wait", type=int, default=0, help="retry for up to N seconds (a cold CDN edge needs a few minutes)")
ap.add_argument("--json", type=Path)
args = ap.parse_args()
ORIGIN = args.origin
pack_dir = args.pack_dir
pack = json.loads((pack_dir / "pack.json").read_text(encoding="utf-8"))
items = []
for dataset in pack["datasets"]:
    manifest = json.loads((pack_dir / "partitions" / f"{dataset}.json").read_text(encoding="utf-8"))
    items += [(f"{dataset}/{p['id']}", p["url"], p["bytes"], p["sha256"]) for p in manifest["partitions"]]


def one(item):
    name, url, size, digest = item
    try:
        return name, check_file(name, url, size, digest, ORIGIN, True)
    except OSError as error:
        return name, [f"network error: {type(error).__name__}: {error}"]


deadline = time.time() + args.wait
report, pending = {}, items
while pending:
    with ThreadPoolExecutor(4) as pool:
        for name, problems in pool.map(one, pending):
            report[name] = problems
    pending = [item for item in pending if report[item[0]]]
    if not pending or time.time() >= deadline:
        break
    print(f"{len(pending)} not ready; retrying in 15 s", flush=True)
    time.sleep(15)

overview = pack["overview"]
status, headers, body = request(overview["url"], "GET", {"Origin": ORIGIN, "Accept-Encoding": "identity"})
report["overview"] = [] if status == 200 and hashlib.sha256(body).hexdigest() == overview["sha256"] else [f"status {status}, {len(body)} bytes"]
failed = {name: problems for name, problems in report.items() if problems}
for name, problems in failed.items():
    print("FAIL", name, problems)
print(f"RESULT: {len(report) - len(failed)} of {len(report)} files passed")
if args.json:
    args.json.write_text(
        json.dumps({"base_url": pack["host"]["base_url"], "origin": ORIGIN, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "problems": report}, indent=2) + "\n", encoding="utf-8")
sys.exit(1 if failed else 0)
