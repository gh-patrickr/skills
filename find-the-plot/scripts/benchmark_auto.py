#!/usr/bin/env python3
"""Regression benchmark for `find_plot.py auto` against already-solved listings.

Input: JSON mapping listing URL -> confirmed ID_DZIALKI (or [ID, ...] lists).
For each listing it runs `auto --blind --no-ortho --max-photos 0` (ignoring any saved
exact pin / prior Antigravity comment) and reports the rank of the confirmed parcel in
the scored candidate list. Use it after changing scoring or search logic:

    python3 benchmark_auto.py ground_truth.json --out /tmp/ftp_bench --workers 4 --limit 60
"""

from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run_one(url: str, truth: str, out_root: Path, timeout: int) -> dict:
    slug = url.rstrip("/").split("/listing/")[-1].replace("/", "_")
    out = out_root / slug
    t0 = time.time()
    try:
        subprocess.run(
            [sys.executable, str(HERE / "find_plot.py"), "auto", url, "--out", str(out),
             "--blind", "--no-ortho", "--max-photos", "0"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"url": url, "truth": truth, "rank": None, "status": "timeout", "s": timeout}
    rank = None
    n = 0
    stage = None
    offplan = False
    has_web_q = False
    try:
        matches = json.loads((out / "matches.json").read_text(encoding="utf-8"))
        n = len(matches)
        for i, m in enumerate(matches, 1):
            if m["id_dzialki"] == truth:
                rank = i
                break
        sm = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        stage = sm.get("stage")
        offplan = bool((sm.get("fingerprint") or {}).get("is_offplan"))
        has_web_q = bool(sm.get("suggested_web_queries"))
    except (OSError, ValueError):
        pass
    return {"url": url, "truth": truth, "rank": rank, "n": n, "stage": stage,
            "offplan": offplan, "has_web_q": has_web_q,
            "status": "ok" if n else "no-candidates", "s": round(time.time() - t0, 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ground_truth")
    ap.add_argument("--out", default="/tmp/ftp_bench")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()
    gt = json.loads(Path(args.ground_truth).read_text(encoding="utf-8"))
    items = [(u, v[0] if isinstance(v, list) else v) for u, v in gt.items()]
    if args.limit:
        items = items[: args.limit]
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        res = list(ex.map(lambda it: run_one(it[0], it[1], out_root, args.timeout), items))
    (out_root / "benchmark.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    buckets = collections.Counter()
    for r in res:
        k = r["rank"]
        buckets["top1" if k == 1 else "top3" if k and k <= 3 else "top6" if k and k <= 6 else
                "top12" if k and k <= 12 else "found>12" if k else r["status"] if r["status"] != "ok" else "not-in-list"] += 1
    total = len(res)
    top12_cum = buckets["top1"] + buckets["top3"] + buckets["top6"] + buckets["top12"]
    found_cum = top12_cum + buckets["found>12"]
    missed_offplan = sum(1 for r in res if r["rank"] is None and r.get("offplan"))
    print(f"{total} listings (in top-12 sheet: {top12_cum}/{total} = {100.0 * top12_cum / max(total, 1):.0f}%, "
          f"in matches: {found_cum}/{total} = {100.0 * found_cum / max(total, 1):.0f}%, "
          f"missed off-plan w/ web fast-track: {missed_offplan})")
    for key in ("top1", "top3", "top6", "top12", "found>12", "not-in-list", "no-candidates", "timeout"):
        print(f"  {key:14s} {buckets[key]:4d}  ({100.0 * buckets[key] / max(total, 1):.0f}%)")
    print(f"  median runtime {sorted(r['s'] for r in res)[total // 2] if total else 0}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
