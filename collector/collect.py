"""One collector run: source lists (dnb, kfs, ...) -> checks -> GPX
(changed only) -> lines -> data/index.json (1.0 contract, Durunubi only),
data/index_v2.json (every source), data/courses/*.json, state/gpx.json.

Usage (from the repository root):
    python3 -m collector.collect [--refresh-gpx]
        [--commit-message-file PATH] [--notice-file PATH]

Exit codes: 0 written, 1 aborted by a run guard (nothing written),
2 configuration error, 3 API call failed (nothing written), 4 unexpected.
Only the Durunubi source can abort or fail a run; another source that fails
or trips a run guard is skipped and keeps its previous data (notice ⚠️).
The key comes from DATA_GO_KR_SERVICE_KEY, else ~/.secrets/datagokr/service_key;
the juso geocoder keys (optional: without them std uses state/geocode.json
only) from JUSO_SEARCH_KEY / JUSO_COORD_KEY, else ~/.secrets/juso/. No key
is ever printed or written.
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence, TextIO, Tuple

from . import geocode, guard
from .build import Built, SourceRun, build_outputs, skip_reason
from .config import (
    GEOCODE_OVERRIDES_PATH,
    GEOCODE_PATH,
    JUSO_COORD_KEY_ENV,
    JUSO_COORD_KEY_FILE,
    JUSO_SEARCH_KEY_ENV,
    JUSO_SEARCH_KEY_FILE,
    KEY_ENV,
    KEY_FILE,
    KST,
    SOURCES,
    STATE_PATH,
    STD_IDS_PATH,
)
from .errors import CallFailed, ConfigError, RunAborted
from .geocode import Geocoder
from .http_client import ApiClient, GpxFetcher, Transport, UrllibTransport
from .output import Previous, apply, load_previous
from .sources import LocateTools, Log, Source, enabled_sources
from .std_ids import IdRegistry, dumps_ids
from .state import load_state

EXIT_OK, EXIT_ABORTED, EXIT_CONFIG, EXIT_CALL, EXIT_UNEXPECTED = 0, 1, 2, 3, 4
NOTICE_TITLE = "trail-walk-data 수집"


@dataclass(frozen=True)
class Options:
    repo: Path
    commit_message_file: Optional[Path]
    notice_file: Optional[Path]
    refresh_gpx: bool


def parse_args(argv: Sequence[str]) -> Options:
    parser = argparse.ArgumentParser(prog="collector.collect", description="Collect trail course data.")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repository root (default: current dir)")
    parser.add_argument("--commit-message-file", type=Path, help="write the commit message here on success")
    parser.add_argument("--notice-file", type=Path, help="write the Telegram notice text here")
    parser.add_argument("--refresh-gpx", action="store_true", help="download every GPX file again")
    args = parser.parse_args(list(argv))
    return Options(args.repo, args.commit_message_file, args.notice_file, args.refresh_gpx)


def load_key(env: Mapping[str, str], key_file: Optional[Path]) -> str:
    key = (env.get(KEY_ENV) or "").strip()
    if not key and key_file is not None:
        try:
            key = key_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            key = ""
        except OSError:
            raise ConfigError("service key file unreadable") from None
    if not key:
        raise ConfigError(f"{KEY_ENV} is not set")
    if any(ch.isspace() or ord(ch) < 32 for ch in key):
        raise ConfigError("service key has whitespace or control characters")
    return key


JusoKeys = Optional[Tuple[str, str]]


def _optional_key(env: Mapping[str, str], name: str, key_file: Optional[Path]) -> Tuple[str, Optional[str]]:
    """(key or "", problem or None). Never raises: juso keys are optional."""
    key = (env.get(name) or "").strip()
    if not key and key_file is not None:
        try:
            key = key_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            key = ""
        except OSError:
            return "", f"{name} file unreadable"
    if key and any(ch.isspace() or ord(ch) < 32 for ch in key):
        return "", f"{name} has whitespace or control characters"
    return key, None


def load_juso_keys(
    env: Mapping[str, str], files: Tuple[Optional[Path], Optional[Path]]
) -> Tuple[JusoKeys, List[str], List[str]]:
    """(search key, coordinate key) when both are usable, else None; plus
    every non-empty key read (to scrub from output) and warnings."""
    search, search_problem = _optional_key(env, JUSO_SEARCH_KEY_ENV, files[0])
    coord, coord_problem = _optional_key(env, JUSO_COORD_KEY_ENV, files[1])
    warnings = [problem for problem in (search_problem, coord_problem) if problem]
    secrets = [key for key in (search, coord) if key]
    for name in (JUSO_SEARCH_KEY_ENV, JUSO_COORD_KEY_ENV):
        raw = (env.get(name) or "").strip()
        if raw and raw not in secrets:
            secrets.append(raw)
    return ((search, coord) if search and coord else None), secrets, warnings


def key_scrubber(key: str, out: TextIO, extra: Sequence[str] = ()) -> Log:
    """A logger that never prints a key or its URL-encoded forms."""
    raw = {form for secret in (key, *extra) if secret
           for form in (secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret))}
    forms = sorted(raw, key=len, reverse=True)

    def log(line: str) -> None:
        for form in forms:
            line = line.replace(form, "***")
        print(line, file=out)

    return log


def fetch_checked(
    source: Source, client: ApiClient, previous: Previous, log: Log, tools: Optional[LocateTools] = None
) -> SourceRun:
    """Fetch one source and apply the run guards to it alone (20% rule per
    source). A required source's failure stops the run; another source is
    skipped and keeps its previous data — whatever went wrong.

    A source without coordinates is located after the invalid-row guard;
    the drop guard then counts only courses with a start point. Since the
    geocode cache keeps every point, a juso outage cannot lower that count;
    a lost cache without juso can, and then the source keeps its previous
    data."""
    try:
        fetched = source.fetch(client, log)
        guard.check_invalid(fetched.raw_count, fetched.invalid)
        if source.locate is not None:
            if tools is None:
                raise ConfigError(f"{source.id} needs the geocoder")
            fetched = source.locate(fetched, tools, log)
        guard.check_closed(fetched.raw_count, len(fetched.closed))
        before = sum(1 for item in previous.items.values() if item.get("source") == source.id)
        # Rows the source marks closed are left out on purpose, not lost.
        guard.check_drop(before, len(fetched.courses) + len(fetched.closed))
    except Exception as error:  # noqa: BLE001 — a non-required source never stops the run
        if source.required:
            raise
        reason = skip_reason(error)
        log(f"warning: {source.id} skipped: {reason}; previous data kept")
        return SourceRun(source, None, reason)
    return SourceRun(source, fetched)


def _counts_text(built: Built) -> str:
    return " · ".join(f"{source_id} {count}" for source_id, count in built.counts)


def success_notice(built: Built, invalid: int, geocoder: Optional[Geocoder] = None) -> str:
    lines = [
        f"✅ {NOTICE_TITLE}",
        f"코스 {built.total} (선 없음 {built.no_line}) · 검증 탈락 {invalid}",
        f"출처 {_counts_text(built)}",
        built.diff.counts_text(),
        f"GPX 받기 {built.downloads} (실패 {built.gpx_failed})",
    ]
    if built.out_of_time:
        lines.append(f"⚠️ GPX 시간 초과로 건너뜀 {built.out_of_time} — 이전 선 유지, 다음 회차에 다시 받음")
    if built.closed:
        lines.append(f"폐쇄로 제외 {', '.join(built.closed)}")
    if built.unlocated:
        lines.append(f"지역 걷기길 시작점 좌표 없음으로 제외 {len(built.unlocated)}")
    if built.duplicates:
        lines.append(f"지역 걷기길 같은 행 중복 {len(built.duplicates)} (한 번만 넣음)")
    if geocoder is not None:
        lines.append(geocoder.notice())
    lines.extend(f"⚠️ {source_id} 건너뜀: {reason} — 이전 자료 유지" for source_id, reason in built.skipped)
    return "\n".join(lines) + "\n"


def commit_message(built: Built) -> str:
    message = built.diff.commit_message(built.total, built.no_line)
    message += "".join(f"skipped: {source_id} ({reason}); previous data kept\n" for source_id, reason in built.skipped)
    if built.closed:
        message += f"closed: {', '.join(built.closed)} (left out)\n"
    if built.out_of_time:
        message += f"gpx time budget: {built.out_of_time} courses not downloaded\n"
    if built.unlocated:
        message += f"unlocated: {len(built.unlocated)} std courses without a start point (left out)\n"
    if built.duplicates:
        message += f"duplicates: {len(built.duplicates)} repeated std rows (kept once)\n"
    return message


def _summary(built: Built, invalid: int, elapsed: float) -> List[str]:
    diff, counts = built.diff, sorted(built.point_counts) or [0]
    return [
        f"summary: items={built.total} noLine={built.no_line} invalid={invalid} new={len(diff.new)} "
        f"lineChanged={len(diff.line_changed)} updated={len(diff.updated)} removed={len(diff.removed)} "
        f"gpxDownloaded={built.downloads} gpxFailed={built.gpx_failed} gpxMultiTrack={built.multi_track} "
        f"lineFlipped={built.flipped}",
        f"stats: pointCount min={counts[0]} median={statistics.median(counts):g} max={counts[-1]} "
        f"elapsed={elapsed:.1f}s",
        "sources: " + " ".join(f"{source_id}={count}" for source_id, count in built.counts)
        + "".join(f" skipped={source_id}" for source_id, _ in built.skipped)
        + (f" closed={','.join(built.closed)}" if built.closed else "")
        + (f" gpxOutOfTime={built.out_of_time}" if built.out_of_time else "")
        + (f" unlocated={len(built.unlocated)}" if built.unlocated else "")
        + (f" duplicates={len(built.duplicates)}" if built.duplicates else ""),
    ]


def collect_once(
    options: Options,
    key: str,
    transport: Transport,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    now: Callable[[], datetime],
    log: Log,
    juso_keys: JusoKeys = None,
) -> Tuple[str, str]:
    """Runs and writes; returns (commit message, notice). Raises on abort."""
    started = monotonic()
    sources = enabled_sources(SOURCES)  # before any call: a bad switch is a config error
    # UTC with "Z": the app template envelope parser rejects offsets like +09:00.
    generated_at = now().astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    previous = load_previous(options.repo)
    state, state_warning = load_state(options.repo / STATE_PATH)
    for warning in (previous.warning, state_warning):
        if warning:
            log(f"warning: {warning}")
    geocoder = _geocoder(sources, options.repo, transport, juso_keys, generated_at[:10], sleep, monotonic, log)
    ids = IdRegistry.load(options.repo / STD_IDS_PATH)
    previous_std = frozenset(i for i, item in previous.items.items() if item.get("source") == "std")
    tools = LocateTools(geocoder, ids, previous_std) if geocoder is not None else None
    client = ApiClient(transport, key, sleep)
    runs = [fetch_checked(source, client, previous, log, tools) for source in sources]
    fetcher = GpxFetcher(transport, sleep, monotonic)
    built = build_outputs(runs, previous, options.repo, state, fetcher, options.refresh_gpx, generated_at, log, monotonic)
    extra_state = {}
    if geocoder is not None and geocoder.dirty:
        extra_state[GEOCODE_PATH] = geocoder.dumps()
    if ids.dirty:
        extra_state[STD_IDS_PATH] = dumps_ids(ids.entries)
    stats = apply(options.repo, built.index, built.course_docs, built.state_text, index_v2=built.index_v2,
                  extra_state=extra_state)
    log(f"written: courses={stats.courses_written} deleted={stats.courses_deleted}")
    invalid = sum(run.fetched.invalid for run in runs if run.fetched is not None)
    for line in _summary(built, invalid, monotonic() - started):
        log(line)
    return commit_message(built), success_notice(built, invalid, geocoder)


def _geocoder(
    sources: Sequence[Source],
    repo: Path,
    transport: Transport,
    juso_keys: JusoKeys,
    today: str,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    log: Log,
) -> Optional[Geocoder]:
    """The run's geocoder when a switched-on source needs one."""
    if not any(source.locate is not None for source in sources):
        return None
    cache, warning = geocode.load_cache(repo / GEOCODE_PATH)
    overrides, override_warning = geocode.load_overrides(repo / GEOCODE_OVERRIDES_PATH)
    for text in (warning, override_warning):
        if text:
            log(f"warning: {text}")
    if juso_keys is None:
        log("info: juso keys not set; geocoding from state/geocode.json only")
    return geocode.make_geocoder(transport, juso_keys, cache, today, sleep, monotonic, log, overrides=overrides)


def _write(path: Optional[Path], text: str) -> None:
    if path is not None:
        path.write_text(text, encoding="utf-8")


def run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    transport: Transport,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    now: Callable[[], datetime],
    out: TextIO,
    key_file: Optional[Path],
    juso_key_files: Tuple[Optional[Path], Optional[Path]] = (None, None),
) -> int:
    options = parse_args(argv)
    juso_keys, juso_secrets, juso_warnings = load_juso_keys(env, juso_key_files)
    log: Log = key_scrubber("", out, juso_secrets)
    keep = "이전 자료 유지"
    try:
        key = load_key(env, key_file)
        log = key_scrubber(key, out, juso_secrets)
        for warning in juso_warnings:
            log(f"warning: {warning}; geocoding from state/geocode.json only")
        message, notice = collect_once(options, key, transport, sleep, monotonic, now, log, juso_keys)
    except ConfigError as error:
        code, notice = EXIT_CONFIG, f"❌ {NOTICE_TITLE} 설정 오류: {error}\n"
        log(f"config error: {error}")
    except CallFailed as error:
        code, notice = EXIT_CALL, f"❌ {NOTICE_TITLE} 실패: API 호출 실패 ({error.describe()}) — {keep}\n"
        log(f"call failed: {error.describe()}")
    except RunAborted as error:
        code, notice = EXIT_ABORTED, f"❌ {NOTICE_TITLE} 중단 (20% 규칙): {error} — {keep}\n"
        log(f"aborted: {error}")
    except Exception as error:  # noqa: BLE001 — print the type only: messages may carry URLs
        code, notice = EXIT_UNEXPECTED, f"❌ {NOTICE_TITLE} 예기치 않은 오류 ({type(error).__name__}) — {keep}\n"
        log(f"unexpected error ({type(error).__name__})")
    else:
        code = EXIT_OK
        _write(options.commit_message_file, message)
    _write(options.notice_file, notice)
    return code


def main() -> int:
    return run(
        sys.argv[1:],
        env=os.environ,
        transport=UrllibTransport(),
        sleep=time.sleep,
        monotonic=time.monotonic,
        now=lambda: datetime.now(KST),
        out=sys.stdout,
        key_file=KEY_FILE,
        juso_key_files=(JUSO_SEARCH_KEY_FILE, JUSO_COORD_KEY_FILE),
    )


if __name__ == "__main__":
    sys.exit(main())
