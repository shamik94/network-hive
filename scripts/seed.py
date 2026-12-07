"""Bulk-ingest startup URLs from a text file via the running API.

Usage:
    python scripts/seed.py urls.txt [--api http://localhost:8000]

One URL per line; blank lines and lines starting with '#' are ignored.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx


def read_urls(path: Path) -> list[str]:
    urls = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--poll", type=float, default=5.0, help="seconds between status checks")
    args = parser.parse_args(argv)

    urls = read_urls(args.file)
    if not urls:
        print(f"no URLs in {args.file}", file=sys.stderr)
        return 1

    with httpx.Client(base_url=args.api, timeout=30) as client:
        r = client.post("/ingest/batch", json={"urls": urls})
        r.raise_for_status()
        job_id = r.json()["job_id"]
        print(f"job {job_id}: {len(urls)} URLs queued (max 3 at a time)")
        seen = 0
        while True:
            time.sleep(args.poll)
            job = client.get(f"/ingest/batch/{job_id}").json()
            for res in job["results"][seen:]:
                if "error" in res:
                    print(f"  FAIL {res['url']}: {res['error']}")
                else:
                    print(f"  ok   {res['url']} -> entity {res['entity_id']}")
            seen = len(job["results"])
            if job["status"] == "finished":
                print(f"done: {job['done']} ok, {job['failed']} failed")
                return 0 if job["failed"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
