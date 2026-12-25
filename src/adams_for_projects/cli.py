from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from typing import Any, Dict, Iterator, List, NamedTuple, Tuple

from .aps_client import APSClient, APSClientError
from .scoring import score_title, infer_angle, doc_bonus
from .review import classify_title
from .cache import ensure_cache_dir, save_json
from .exporter import write_run_artifact

TOOL_NAME = "adams-for-projects"
TOOL_VERSION = "0.2.0"

ANSI = {
    "reset": "\x1b[0m",
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "bright_yellow": "\x1b[93m",
    "gray": "\x1b[90m",
}

def _use_color(mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    return sys.stdout.isatty()

def _paint(s: str, color: str, enabled: bool) -> str:
    if not enabled:
        return s
    return f"{ANSI.get(color,'')}{s}{ANSI['reset']}"

def _sev_for_score(score: int) -> Tuple[str, str]:
    if score >= 28:
        return ("SEV:CRITICAL", "red")
    if score >= 22:
        return ("SEV:VERY_HIGH", "bright_yellow")
    if score >= 14:
        return ("SEV:HIGH", "yellow")
    if score >= 8:
        return ("SEV:MED", "green")
    return ("SEV:LOW", "gray")

def _parse_requested_date(args) -> dt.date:
    if getattr(args, "today", False):
        return dt.date.today()
    if getattr(args, "date", None):
        return dt.datetime.strptime(args.date, "%Y-%m-%d").date()
    return dt.date.today()

def _doc_title(doc: Dict[str, Any]) -> str:
    return (doc.get("DocumentTitle") or doc.get("documentTitle") or doc.get("title") or "").strip()

def _doc_accession(doc: Dict[str, Any]) -> str:
    return (doc.get("AccessionNumber") or doc.get("accessionNumber") or doc.get("accession") or "").strip()

def _doc_docket(doc: Dict[str, Any]) -> List[str]:
    """
    Normalize docket(s) to a list of strings for export friendliness.
    """
    v = doc.get("DocketNumber") or doc.get("docketNumber") or ""
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        # sometimes multiple dockets in one string separated by commas
        parts = [p.strip() for p in v.split(",")]
        return [p for p in parts if p]
    return []

def _doc_project(doc: Dict[str, Any]) -> str:
    v = doc.get("ProjectNumber") or doc.get("projectNumber") or ""
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v).strip() if v else ""

def _doc_url(doc: Dict[str, Any]) -> str:
    return (doc.get("Url") or doc.get("url") or doc.get("ADAMSUrl") or "").strip()

def _normalize_title_for_cluster(title: str) -> str:
    t = (title or "").lower().strip()
    t = t.replace("&", "and")
    t = re.sub(r"\b(attachment|enclosure|cover letter|supplement|appendix|exhibit)\b\s*[:\-]?\s*\d*\s*", "", t)
    t = re.sub(r"\b(rev|revision)\b\s*\d+\b", "", t)
    t = re.sub(r"\b(corrected copy)\b", "", t)
    t = re.sub(r"\(epid[^)]*\)", "", t).strip()
    t = re.sub(r"\(docket[^)]*\)", "", t).strip()
    t = t.replace(" - ", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t

_EPID_RE = re.compile(r"\bEPID\s*([A-Z]-\d{4}-[A-Z]{3}-\d{4})\b", re.IGNORECASE)
_NEI_RE = re.compile(r"\bNEI\s*(\d{2})\s*-\s*(\d{2})\b", re.IGNORECASE)

def _extract_epid(title: str) -> str:
    m = _EPID_RE.search(title or "")
    return m.group(1).upper() if m else ""

def _extract_nei_id(title: str) -> str:
    m = _NEI_RE.search(title or "")
    if not m:
        return ""
    return f"{m.group(1)}-{m.group(2)}"


# A full LER number alone is not unique across facilities. Keep the entire
# facility, unit, subject and revision text, stripping only a filing wrapper.
_LER_REFERENCE = re.compile(r"\b(?:ler|licensee event report)\b.*\d{3,4}-\d{2,3}")
_LER_REPORT = re.compile(
    r"(?:submittal of )?(?:ler|licensee event report(?: \(ler\))?) "
    r"(?P<report>\d{4}-\d{3}-\d{2} for [a-z0-9][^,]*?\b(?:plant|station),? "
    r"units? (?:no\.? )?\d+\b.*)"
)


class _LerKey(NamedTuple):
    report: str
    dockets: tuple[str, ...]
    unscoped_accession: str = ""


def _with_ler_keys(
    docs: List[Dict[str, Any]],
) -> Iterator[tuple[Dict[str, Any], _LerKey | None]]:
    """Resolve docket gaps only after seeing all competing scopes for the day."""
    known: dict[str, set[tuple[str, ...]]] = {}
    rows: list[tuple[Dict[str, Any], _LerKey | None]] = []
    for doc in docs:
        title = " ".join(_doc_title(doc).casefold().split())
        match = _LER_REPORT.fullmatch(title)
        if not match and not _LER_REFERENCE.search(title):
            rows.append((doc, None))
            continue
        # Other numbered references keep their literal title. Do not pass
        # corrections or supplements through the generic revision stripper.
        report = match["report"] if match else "reference:" + title
        dockets = tuple(sorted(set(_doc_docket(doc))))
        if match and dockets:
            known.setdefault(report, set()).add(dockets)
        rows.append((doc, _LerKey(report, dockets)))

    for doc, key in rows:
        if key is not None and not key.dockets:
            scopes = known.get(key.report, set())
            scope = next(iter(scopes)) if len(scopes) == 1 else ()
            if len(scope) == 1:
                key = _LerKey(key.report, scope)
            else:
                # Never use an unsourced docket to connect conflicting sets.
                key = _LerKey(key.report, (), _doc_accession(doc))
        yield doc, key


def _topic_fingerprint(best_doc: Dict[str, Any]) -> str:
    title = _doc_title(best_doc)
    epid = _extract_epid(title)
    if epid:
        return f"EPID::{epid}"
    nei = _extract_nei_id(title)
    if nei:
        return f"NEI::{nei}"
    proj = _doc_project(best_doc)
    if proj:
        return f"PROJ::{proj}"
    norm = _normalize_title_for_cluster(title)
    dockets = _doc_docket(best_doc)
    docket_hint = dockets[0] if dockets else ""
    return f"TITLE::{norm}||{docket_hint}"

def _fetch_with_fallback(client: APSClient, day: dt.date, args) -> Tuple[dt.date, List[Dict[str, Any]]]:
    """
    RECENT v1 behavior: fallback to previous day when today is empty.
    """
    attempt = 0
    cur = day
    while True:
        docs, _oldest = client.fetch_docs_added_on_date(
            cur, max_pages=args.max_pages, page_size=100, stop_when_older=True
        )
        if docs:
            if cur != day:
                print(f"[+] Using last posting day: {cur} (found {len(docs)} docs)")
            return cur, docs

        if attempt >= args.fallback_days:
            print(f"[!] No documents found for {day} and the previous {args.fallback_days} day(s).")
            return day, []

        prev = cur - dt.timedelta(days=1)
        print(f"[!] No documents found for {cur}, checking previous day ({prev}) ...")
        cur = prev
        attempt += 1

def _source_order(doc: Dict[str, Any], key: _LerKey | None) -> tuple:
    # Break ties only after review rank and title. Cross-Talk captures one
    # accession, so prefer a docketed original PDF over an HTML package.
    acc = _doc_accession(doc)
    url = _doc_url(doc)
    report_pdf = (
        key is not None and not key.report.startswith("reference:")
        and bool(_doc_docket(doc)) and re.fullmatch(r"ML(?:\d{9}|\d{5}[A-Z]\d{3})", acc)
        and url == f"https://www.nrc.gov/docs/{acc[:6]}/{acc}.pdf"
    )
    return (not report_pdf, acc, not url, url)


def _cluster_entries(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    clusters: Dict[_LerKey | tuple[str, str], Dict[str, Any]] = {}

    for d, ler_key in _with_ler_keys(docs):
        title = _doc_title(d)
        if not title:
            continue

        review = classify_title(title)
        score, hits = score_title(title)
        score += doc_bonus(title)

        key = ler_key or (_normalize_title_for_cluster(title), ",".join(_doc_docket(d)))

        acc = _doc_accession(d) or "UNKNOWN"
        url = _doc_url(d)
        entry = clusters.get(key)
        if entry is None:
            clusters[key] = {
                "review": review,
                "best_score": score,
                "best_hits": hits,
                "best_doc": d,
                "ler_key": ler_key,
                "accessions": [acc],
                "urls": {url} if url else set(),
            }
        else:
            entry["accessions"].append(acc)
            if url:
                entry["urls"].add(url)
            if (-review["rank_score"], title.casefold(), _source_order(d, ler_key)) < (
                *_entry_sort_key(entry)[:2], _source_order(entry["best_doc"], ler_key)
            ):
                entry["review"] = review
                entry["best_score"] = score
                entry["best_hits"] = hits
                entry["best_doc"] = d

    for entry in clusters.values():
        entry["accessions"] = sorted(set(entry["accessions"]))
        entry["angle"] = infer_angle(_doc_title(entry["best_doc"]), entry["best_hits"])

    return sorted(clusters.values(), key=_entry_sort_key)

def _entry_sort_key(entry: Dict[str, Any]) -> Tuple[int, str, str]:
    return (-entry["review"]["rank_score"], _doc_title(entry["best_doc"]).casefold(), _doc_accession(entry["best_doc"]))


def _top_topics_no_repeats(docs: List[Dict[str, Any]], top_n: int) -> List[Dict[str, Any]]:
    # Finish grouping before truncating so later members of selected topics are
    # retained. The highest-priority representative wins; legacy scores do not.
    by_fingerprint: Dict[str | _LerKey, Dict[str, Any]] = {}
    for candidate in _cluster_entries(docs):
        # Never re-merge separate reports via a shared project, EPID or NEI ID.
        ler_key = candidate.pop("ler_key")
        fp = ler_key or _topic_fingerprint(candidate["best_doc"])
        candidate["dockets"] = list(ler_key.dockets) if ler_key else _doc_docket(candidate["best_doc"])
        existing = by_fingerprint.get(fp)
        if existing is None:
            by_fingerprint[fp] = candidate
        else:
            existing["accessions"] = sorted(set(existing["accessions"] + candidate["accessions"]))
            existing["urls"].update(candidate["urls"])
    selected = sorted(by_fingerprint.values(), key=_entry_sort_key)[:max(0, top_n)]
    for entry in selected:
        primary = _doc_url(entry["best_doc"])
        entry["urls"] = sorted(entry["urls"], key=lambda u: (u != primary, u))
    return selected

def cmd_run(args) -> int:
    requested_day = _parse_requested_date(args)
    color_on = _use_color(args.color)

    print(f"[+] Fetching newest docs and filtering locally for {requested_day} (max_pages={args.max_pages}) ...")

    try:
        client = APSClient(args.key, debug=args.debug)
        used_day, all_docs = _fetch_with_fallback(client, requested_day, args)
    except APSClientError as e:
        print(f"[!] ERROR: {e}")
        return 2

    cache_dir = ensure_cache_dir("cache")
    cache_path = cache_dir / f"{used_day}.json"
    save_json(cache_path, {"requested_date": str(requested_day), "used_date": str(used_day), "docs": all_docs})
    print(f"[+] Retrieved {len(all_docs)} docs for {used_day}. Cached to {cache_path}")

    topics = _top_topics_no_repeats(all_docs, top_n=args.top)

    print(f"\nTop {args.top} topics (no repeats):")
    export_topics: List[Dict[str, Any]] = []

    for i, t in enumerate(topics, start=1):
        best = t["best_doc"]
        title = _doc_title(best)
        acc = _doc_accession(best)
        dockets = t["dockets"]
        score = t["best_score"]
        hits = t["best_hits"]
        files = t["accessions"]

        sev_label, sev_color = _sev_for_score(score)
        review = t["review"]
        review_color = {"HIGH": "yellow", "MEDIUM": "green", "BACKGROUND": "gray"}[review["priority"]]
        priority_txt = _paint(f"REVIEW:{review['priority']}", review_color, color_on)

        print(f"\n#{i}  {priority_txt}  {acc}  (cluster {len(files)} files){'  docket ' + ','.join(dockets) if dockets else ''}")
        print(f"     {title}")
        print(f"     {review['document_type']}")
        for reason in review["reasons"]:
            print(f"     {reason}")
        show = ", ".join(files[:6])
        if len(files) > 6:
            show += f", … (+{len(files)-6} more)"
        print(f"     files: {show}")
        for url in t["urls"]:
            print(f"     url: {url}")

        # Agent-friendly topic entry
        sev_name = sev_label.split(":", 1)[1] if ":" in sev_label else sev_label
        export_topics.append({
            "rank": i,
            "review": review,
            "score": score,
            "severity": sev_name,
            "title": title,
            "angle": t["angle"],
            "hits": hits,
            "dockets": dockets,
            "accessions": files,
            "best_accession": acc,
            "urls": t["urls"],
        })

    # Export run artifact JSON
    if args.export_json:
        out_path = write_run_artifact(
            export_dir=args.export_dir,
            tool_name=TOOL_NAME,
            version=TOOL_VERSION,
            mode="recent",
            requested_date=str(requested_day),
            used_date=str(used_day),
            max_pages=args.max_pages,
            page_size=100,
            fallback_days=args.fallback_days,
            docs_total_for_used_date=len(all_docs),
            topics=export_topics,
        )
        print(f"\n[+] Exported run artifact: {out_path}")

    return 0

def cmd_probe(args) -> int:
    requested_day = _parse_requested_date(args)
    try:
        client = APSClient(args.key, debug=args.debug)
        used_day, docs = _fetch_with_fallback(client, requested_day, args)
    except APSClientError as e:
        print(f"[!] ERROR: {e}")
        return 2
    print(f"[+] requested={requested_day} used={used_day} docs={len(docs)}")
    return 0

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="adams", description="ADAMS for Projects: daily APS scanner")
    p.add_argument("--key", default=os.environ.get("APS_KEY", ""), help="APS subscription key (or set APS_KEY env var)")
    p.add_argument("--today", action="store_true", help="Use today's date")
    p.add_argument("--date", help="Use a specific date YYYY-MM-DD")
    p.add_argument("--top", type=int, default=5, help="How many top topics to display")
    p.add_argument("--max-pages", type=int, default=10, help="Safety cap on pages fetched (page size=100)")
    p.add_argument("--fallback-days", type=int, default=7, help="If 0 docs, check previous days up to this many")
    p.add_argument("--debug", action="store_true", help="Verbose debug output")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto", help="ANSI color output")

    # NEW: export
    p.add_argument("--export-json", action="store_true", help="Write an agent-friendly JSON artifact to reports/")
    p.add_argument("--export-dir", default="reports", help="Export directory for run artifacts (default: reports)")

    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="Probe daily docs (with fallback)").set_defaults(func=cmd_probe)
    sub.add_parser("run", help="Rank docs (with fallback + no repeats)").set_defaults(func=cmd_run)
    return p

def main(argv=None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.key:
        raise SystemExit("No APS key provided. Set APS_KEY env var or pass --key.")
    raise SystemExit(args.func(args))

