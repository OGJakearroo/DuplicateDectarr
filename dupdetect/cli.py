"""Headless scan, for scripting and for checking a build without the GUI.

    DuplicateDectarr --scan <folder> [<folder> ...] --csv results.csv [--report report.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading

from . import __version__
from .engine import export
from .engine.cache import Cache
from .engine.config import AppState, Settings, app_data_dir


def summarize(result) -> dict:
    groups = []
    for g in result.groups:
        groups.append({
            "id": g.gid, "title": g.title, "kind": g.kind, "badges": g.badges, "notes": g.notes,
            "reclaimable": g.reclaimable, "matched_by": sorted(g.matched_by),
            "copies": [{
                "path": c.video.path, "size": c.video.size, "suggestion": c.suggestion, "reason": c.reason,
                "badges": c.badges,
                "resolution": c.video.media.res_label if c.video.media else None,
                "codec": c.video.media.codec if c.video.media else None,
                "hdr": c.video.media.hdr if c.video.media else None,
                "runtime_min": round(c.video.media.duration_s / 60, 1)
                if c.video.media and c.video.media.duration_s else None,
                "extras": len(c.video.extras),
            } for c in g.copies],
        })
    folder_pairs = [{
        "id": p.pid, "folder": p.folder, "duplicate_of": p.other, "relation": p.relation,
        "suggest_remove": p.suggest, "reason": p.reason, "shared": p.shared, "only_here": p.only_here,
        "only_there": p.only_there, "size": p.size,
        "episodes": [{"title": r.title, "verdict": r.verdict, "here": r.here.path if r.here else None,
                      "there": r.there.path if r.there else None} for r in p.rows],
    } for p in result.folder_pairs]
    return {
        "version": __version__, "roots": result.roots, "cancelled": result.cancelled, "stats": result.stats,
        "groups": groups, "folder_pairs": folder_pairs,
        "ignored": [{"path": p, "size": s, "reason": r} for p, s, r in result.ignored],
        "issues": [{"path": i.path, "problem": i.problem, "kind": i.kind} for i in result.issues],
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="DuplicateDectarr", description="Find duplicate movies and TV episodes.")
    ap.add_argument("--scan", nargs="+", metavar="FOLDER", help="scan these folders without opening the window")
    ap.add_argument("--csv", help="write results to this CSV file")
    ap.add_argument("--report", help="write a JSON report to this file")
    ap.add_argument("--min-mb", type=int, help="ignore videos smaller than this (default from settings: 100)")
    ap.add_argument("--full-hash", action="store_true", help="verify exact copies with a full hash")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--no-cache", action="store_true", help="use a throwaway cache")
    args = ap.parse_args(argv)
    if not args.scan:
        ap.print_help()
        return 2
    from .engine.scanner import Scanner
    settings: Settings = AppState.load().settings
    if args.min_mb is not None:
        settings.min_video_mb = args.min_mb
    if args.full_hash:
        settings.full_hash = True
    if args.workers:
        settings.workers = args.workers
    db = os.path.join(app_data_dir(), "cache.sqlite")
    if args.no_cache:
        import tempfile
        db = os.path.join(tempfile.mkdtemp(prefix="dupdetect-"), "cache.sqlite")
    cache = Cache(db)
    cancel = threading.Event()
    try:
        result = Scanner(settings, cache, cancel=cancel).run(args.scan)
    finally:
        cache.close()
    if args.csv:
        export.write_csv(args.csv, result.groups)
    report = summarize(result)
    if args.report:
        with open(args.report, "w", encoding="utf-8", errors="surrogateescape") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
    if sys.stdout:
        try:
            print(f"{len(result.groups)} duplicate groups, "
                  f"{sum(g.reclaimable for g in result.groups) / 1e9:.1f} GB reclaimable, "
                  f"{len(result.issues)} issues, stats={result.stats}")
        except Exception:  # noqa: BLE001 - no console in the windowed build
            pass
    return 0
