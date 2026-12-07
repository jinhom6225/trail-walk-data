"""Fetched sources -> lines -> the documents of one run (nothing written).

Per course: reuse the previous line while the source did not change,
otherwise download the GPX — within the source's time budget, after which
the remaining courses keep their previous line (or none) until the next
run. Per source that was skipped (a non-required
source whose call or run guard failed): carry its previous items, course
files, routes, source entry and state forward unchanged.
"""

from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from . import refetch
from .config import COURSES_DIR, INDEX_V1_SOURCES, SOURCE_NAMES
from .diff import Diff, compare
from .errors import CallFailed, RunAborted
from .geometry import Line
from .http_client import GpxFetcher
from .output import (
    Document,
    Previous,
    course_document,
    index_document,
    index_item,
    index_v2_item,
    keep_generated_at,
    line_from_previous,
    load_course_file,
)
from .records import Course, Route
from .sources import Fetched, Log, Source
from .state import GpxEntry, dumps_state, is_current


@dataclass(frozen=True)
class SourceRun:
    """One source of this run: `fetched` is None when it was skipped."""

    source: Source
    fetched: Optional[Fetched]
    skipped_reason: Optional[str] = None


@dataclass(frozen=True)
class LineOutcome:
    line: Optional[Line]
    entry: Optional[GpxEntry]
    downloaded: bool
    failed: bool
    extra_tracks: bool = False
    out_of_time: bool = False


@dataclass(frozen=True)
class Built:
    index: Document
    index_v2: Document
    course_docs: Dict[str, Document]
    state_text: str
    diff: Diff
    total: int
    no_line: int
    downloads: int
    gpx_failed: int
    multi_track: int
    point_counts: Tuple[int, ...]
    counts: Tuple[Tuple[str, int], ...] = ()
    skipped: Tuple[Tuple[str, str], ...] = ()
    closed: Tuple[str, ...] = ()
    out_of_time: int = 0
    unlocated: Tuple[str, ...] = ()
    duplicates: Tuple[str, ...] = ()
    flipped: int = 0


@dataclass
class _Acc:
    """Mutable accumulator local to one `build_outputs` call."""

    v1_items: List[Document]
    v2_items: List[Document]
    docs: Dict[str, Document]
    state: Dict[str, GpxEntry]
    details_changed: Set[str]
    v1_sources: List[Document]
    v2_sources: List[Document]
    v1_routes: List[Route]
    v2_routes: List[Route]
    downloads: int = 0
    failed: int = 0
    multi_track: int = 0
    out_of_time: int = 0
    flipped: int = 0


@dataclass(frozen=True)
class _Ctx:
    """What every course of one run needs."""

    previous: Previous
    repo: Path
    state: Mapping[str, GpxEntry]
    fetcher: GpxFetcher
    refresh: bool
    generated_at: str
    log: Log
    monotonic: Callable[[], float]


def skip_reason(error: BaseException) -> str:
    """Safe words only: unexpected messages may carry URLs or keys."""
    if isinstance(error, CallFailed):
        return error.describe()
    if isinstance(error, RunAborted):
        return str(error)
    return f"unexpected error ({type(error).__name__})"


def _kept(course: Course, old_line: Optional[Line], entry: Optional[GpxEntry], source: Source,
          last: str, why: str, log: Log, **flags: bool) -> LineOutcome:
    """A download that did not happen or failed: keep the previous line."""
    log(f"warning: gpx {course.id}: {why}; {'kept previous line' if old_line is not None else 'no line'}")
    if source.refetch_days is not None:
        new_entry: Optional[GpxEntry] = refetch.missed(entry, course, last)
    else:
        new_entry = entry if old_line is not None else None
    return LineOutcome(old_line, new_entry, **flags)


def resolve_line(
    course: Course,
    source: Source,
    old_line: Optional[Line],
    entry: Optional[GpxEntry],
    fetcher: GpxFetcher,
    refresh: bool,
    log: Log,
    out_of_time: bool = False,
    today: str = "",
) -> LineOutcome:
    """Reuse the previous line when the source did not change (for a source
    without a change stamp: downloaded less than `refetch_days` ago);
    otherwise download. A failed download, or no time left in the source's
    budget, keeps the previous line."""
    if source.read_line is None:  # a source without GPX files (std): no line, nothing to say
        return LineOutcome(None, None, False, False)
    if course.gpx_url is None:
        log(f"warning: gpx {course.id}: no usable GPX URL; no line")
        return LineOutcome(None, None, False, False)
    tracked = source.refetch_days is not None
    current = refetch.is_recent(entry, course, today, source.refetch_days) if tracked else is_current(entry, course)
    if old_line is not None and current and not refresh:
        return LineOutcome(old_line, entry, False, False)
    if out_of_time:
        return _kept(course, old_line, entry, source, refetch.SKIPPED, "time budget used up", log,
                     downloaded=False, failed=False, out_of_time=True)
    try:
        data = fetcher.fetch(course.gpx_url)
        digest = hashlib.sha256(data).hexdigest()
        unchanged = (tracked and not refresh and old_line is not None and entry is not None
                     and entry.url == course.gpx_url and entry.sha256 == digest)
        read = None if unchanged else source.read_line(data)
    except (CallFailed, ValueError) as error:
        reason = error.describe() if isinstance(error, CallFailed) else str(error)
        return _kept(course, old_line, entry, source, refetch.FAILED, reason, log, downloaded=True, failed=True)
    new_entry = refetch.downloaded(course, digest, today) if tracked else GpxEntry(course.modified, course.gpx_url, digest)
    if read is None:  # same file as last time: same line
        return LineOutcome(old_line, new_entry, True, False)
    note = source.line_note(course, read)
    if note:
        log(f"info: gpx {course.id}: {note}")
    return LineOutcome(read.line, new_entry, True, False, extra_tracks=read.tracks > 1)


def _source_entry(source_id: str, count: int, fetched_at: str) -> Document:
    return {"id": source_id, "name": SOURCE_NAMES[source_id], "count": count, "fetchedAt": fetched_at}


def _fetch_order(source: Source, courses: Sequence[Course], state: Mapping[str, GpxEntry]) -> List[Course]:
    if source.refetch_days is None:
        return list(courses)
    position = {course.id: index for index, course in enumerate(courses)}
    return sorted(courses, key=lambda c: (refetch.priority(state.get(c.id)), position[c.id]))


def _resolve_all(run: SourceRun, ctx: _Ctx, acc: _Acc) -> Dict[str, Tuple[LineOutcome, Optional[Document]]]:
    """Lines of every course, downloaded in priority order within the
    source's time budget, then oriented (`Source.orient`)."""
    source, fetched = run.source, run.fetched
    assert fetched is not None
    started, budget, today = ctx.monotonic(), source.gpx_budget_seconds, ctx.generated_at[:10]
    outcomes: Dict[str, Tuple[LineOutcome, Optional[Document]]] = {}
    for course in _fetch_order(source, fetched.courses, ctx.state):
        old_doc = load_course_file(ctx.repo, course.id)
        old_line = line_from_previous(ctx.previous.items.get(course.id), old_doc)
        out_of_time = budget is not None and ctx.monotonic() - started >= budget
        outcome = resolve_line(course, source, old_line, ctx.state.get(course.id), ctx.fetcher, ctx.refresh,
                               ctx.log, out_of_time, today)
        acc.downloads += outcome.downloaded
        acc.failed += outcome.failed
        acc.multi_track += outcome.extra_tracks
        acc.out_of_time += outcome.out_of_time
        outcomes[course.id] = (outcome, old_doc)
    return _oriented(run, outcomes, ctx, acc)


Outcomes = Dict[str, Tuple[LineOutcome, Optional[Document]]]


def _oriented(run: SourceRun, outcomes: Outcomes, ctx: _Ctx, acc: _Acc) -> Outcomes:
    """The source's lines (downloaded or reused) turned where they run
    against the course name; a turned line is a new line (new hash)."""
    if run.source.orient is None or run.fetched is None:
        return outcomes
    lines = {cid: outcome.line for cid, (outcome, _) in outcomes.items() if outcome.line is not None}
    oriented = run.source.orient(run.fetched.courses, lines)
    acc.flipped += len(oriented.flipped)
    ctx.log(f"oriented {run.source.id}: lines={len(lines)} flipped={len(oriented.flipped)}")
    return {cid: ((dataclasses.replace(outcome, line=oriented.lines[cid]), doc) if cid in oriented.flipped
                  else (outcome, doc))
            for cid, (outcome, doc) in outcomes.items()}


def _add_fetched(acc: _Acc, run: SourceRun, ctx: _Ctx) -> None:
    source, fetched = run.source, run.fetched
    assert fetched is not None
    in_v1 = source.id in INDEX_V1_SOURCES
    outcomes = _resolve_all(run, ctx, acc)
    for course in fetched.courses:
        outcome, old_doc = outcomes[course.id]
        if outcome.entry is not None:
            acc.state[course.id] = outcome.entry
        item = index_item(course, outcome.line)
        doc: Optional[Document] = None
        # 1.0 index sources keep "no line, no file"; other sources keep
        # their text in a file without a line (D32).
        if outcome.line is not None or not in_v1:
            doc = keep_generated_at(course_document(course, outcome.line, ctx.generated_at), old_doc)
            acc.docs[course.id] = doc
            if old_doc is not None and doc != old_doc:
                acc.details_changed.add(course.id)
        acc.v2_items.append(index_v2_item(item, doc))
        if in_v1:
            acc.v1_items.append(item)
    entry = _source_entry(source.id, len(fetched.courses), ctx.generated_at)
    # A source with nothing to publish yet (std before any address was
    # located) is not listed; the 1.0 index sources always are.
    if fetched.courses or in_v1:
        acc.v2_sources.append(entry)
    acc.v2_routes.extend(fetched.routes)
    if in_v1:
        acc.v1_sources.append(entry)
        acc.v1_routes.extend(fetched.routes)


def _route(document: Document) -> Optional[Route]:
    values = [document.get(key) for key in ("id", "source", "name", "summary")]
    return Route(*values) if all(isinstance(v, str) for v in values) else None  # type: ignore[arg-type]


def _keep_files_and_state(acc: _Acc, source_id: str, repo: Path, state: Mapping[str, GpxEntry]) -> None:
    """No previous items to carry (index_v2.json unreadable): at least keep
    this source's course files and state entries for the next good run."""
    courses_dir = repo / COURSES_DIR
    if courses_dir.exists():
        for path in sorted(courses_dir.glob(f"{source_id}-*.json")):
            doc = load_course_file(repo, path.stem)
            if doc is not None:
                acc.docs[path.stem] = doc
    acc.state.update({cid: entry for cid, entry in state.items() if cid.startswith(source_id + "-")})


def _carry_forward(acc: _Acc, source_id: str, previous: Previous, repo: Path, state: Mapping[str, GpxEntry]) -> None:
    """A skipped source keeps exactly what the last good run published."""
    items = [item for item in previous.items.values() if item.get("source") == source_id]
    if not items:
        _keep_files_and_state(acc, source_id, repo, state)
        return
    for item in items:
        doc = load_course_file(repo, item["id"])
        if doc is not None:
            acc.docs[item["id"]] = doc
        if item["id"] in state:
            acc.state[item["id"]] = state[item["id"]]
        acc.v2_items.append(dict(item) if "detailHash" in item else index_v2_item(item, doc))
    acc.v2_sources.extend(s for s in previous.sources if s.get("id") == source_id)
    acc.v2_routes.extend(r for r in map(_route, previous.routes) if r is not None and r.source == source_id)


def _new_acc() -> _Acc:
    return _Acc([], [], {}, {}, set(), [], [], [], [])


def _merge(into: _Acc, part: _Acc) -> None:
    for name in ("v1_items", "v2_items", "v1_sources", "v2_sources", "v1_routes", "v2_routes"):
        getattr(into, name).extend(getattr(part, name))
    into.docs.update(part.docs)
    into.state.update(part.state)
    into.details_changed |= part.details_changed
    for name in ("downloads", "failed", "multi_track", "out_of_time", "flipped"):
        setattr(into, name, getattr(into, name) + getattr(part, name))


def _source_part(run: SourceRun, ctx: _Ctx) -> Tuple[_Acc, Optional[str]]:
    """One source's share of the run, and why it was skipped (if it was).
    A non-required source that breaks while building is carried forward."""
    part = _new_acc()
    if run.fetched is None:
        _carry_forward(part, run.source.id, ctx.previous, ctx.repo, ctx.state)
        return part, run.skipped_reason or ""
    try:
        _add_fetched(part, run, ctx)
    except Exception as error:  # noqa: BLE001 — a non-required source never stops the run
        if run.source.required:
            raise
        reason = skip_reason(error)
        ctx.log(f"warning: {run.source.id} skipped: {reason}; previous data kept")
        part = _new_acc()
        _carry_forward(part, run.source.id, ctx.previous, ctx.repo, ctx.state)
        return part, reason
    return part, None


def build_outputs(
    runs: Sequence[SourceRun],
    previous: Previous,
    repo: Path,
    state: Mapping[str, GpxEntry],
    fetcher: GpxFetcher,
    refresh: bool,
    generated_at: str,
    log: Log,
    monotonic: Callable[[], float],
) -> Built:
    ctx = _Ctx(previous, repo, state, fetcher, refresh, generated_at, log, monotonic)
    acc = _new_acc()
    counts: List[Tuple[str, int]] = []
    skipped: List[Tuple[str, str]] = []
    closed: List[str] = []
    unlocated: List[str] = []
    duplicates: List[str] = []
    for run in runs:
        part, reason = _source_part(run, ctx)
        _merge(acc, part)
        counts.append((run.source.id, len(part.v2_items)))
        if reason is not None:
            skipped.append((run.source.id, reason))
        elif run.fetched is not None:
            closed.extend(run.fetched.closed)
            unlocated.extend(run.fetched.unlocated)
            duplicates.extend(run.fetched.duplicates)
    return Built(
        index=index_document(generated_at, acc.v1_sources, acc.v1_routes, acc.v1_items),
        index_v2=index_document(generated_at, acc.v2_sources, acc.v2_routes, acc.v2_items),
        course_docs=acc.docs,
        state_text=dumps_state(acc.state),
        diff=compare(previous.items, acc.v2_items, acc.details_changed),
        total=len(acc.v2_items),
        no_line=sum(1 for item in acc.v2_items if not item["hasLine"]),
        downloads=acc.downloads,
        gpx_failed=acc.failed,
        multi_track=acc.multi_track,
        point_counts=tuple(doc["pointCount"] for doc in acc.docs.values() if isinstance(doc.get("pointCount"), int)),
        counts=tuple(counts),
        skipped=tuple(skipped),
        closed=tuple(closed),
        out_of_time=acc.out_of_time,
        unlocated=tuple(unlocated),
        duplicates=tuple(duplicates),
        flipped=acc.flipped,
    )
