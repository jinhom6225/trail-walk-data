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
it is never printed or written.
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

from . import guard
from .build import Built, SourceRun, build_outputs, skip_reason
from .config import KEY_ENV, KEY_FILE, KST, SOURCES, STATE_PATH
from .errors import CallFailed, ConfigError, RunAborted
from .http_client import ApiClient, GpxFetcher, Transport, UrllibTransport
from .output import Previous, apply, load_previous
from .sources import Log, Source, enabled_sources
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


def key_scrubber(key: str, out: TextIO) -> Log:
    """A logger that never prints the key or its URL-encoded forms."""
    forms = sorted({key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)}, key=len, reverse=True)

    def log(line: str) -> None:
        for form in forms:
            line = line.replace(form, "***")
        print(line, file=out)

    return log


def fetch_checked(source: Source, client: ApiClient, previous: Previous, log: Log) -> SourceRun:
    """Fetch one source and apply the run guards to it alone (20% rule per
    source). A required source's failure stops the run; another source is
    skipped and keeps its previous data — whatever went wrong."""
    try:
        fetched = source.fetch(client, log)
        guard.check_invalid(fetched.raw_count, fetched.invalid)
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


def success_notice(built: Built, invalid: int) -> str:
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
    lines.extend(f"⚠️ {source_id} 건너뜀: {reason} — 이전 자료 유지" for source_id, reason in built.skipped)
    return "\n".join(lines) + "\n"


def commit_message(built: Built) -> str:
    message = built.diff.commit_message(built.total, built.no_line)
    message += "".join(f"skipped: {source_id} ({reason}); previous data kept\n" for source_id, reason in built.skipped)
    if built.closed:
        message += f"closed: {', '.join(built.closed)} (left out)\n"
    if built.out_of_time:
        message += f"gpx time budget: {built.out_of_time} courses not downloaded\n"
    return message


def _summary(built: Built, invalid: int, elapsed: float) -> List[str]:
    diff, counts = built.diff, sorted(built.point_counts) or [0]
    return [
        f"summary: items={built.total} noLine={built.no_line} invalid={invalid} new={len(diff.new)} "
        f"lineChanged={len(diff.line_changed)} updated={len(diff.updated)} removed={len(diff.removed)} "
        f"gpxDownloaded={built.downloads} gpxFailed={built.gpx_failed} gpxMultiTrack={built.multi_track}",
        f"stats: pointCount min={counts[0]} median={statistics.median(counts):g} max={counts[-1]} "
        f"elapsed={elapsed:.1f}s",
        "sources: " + " ".join(f"{source_id}={count}" for source_id, count in built.counts)
        + "".join(f" skipped={source_id}" for source_id, _ in built.skipped)
        + (f" closed={','.join(built.closed)}" if built.closed else "")
        + (f" gpxOutOfTime={built.out_of_time}" if built.out_of_time else ""),
    ]


def collect_once(
    options: Options,
    key: str,
    transport: Transport,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    now: Callable[[], datetime],
    log: Log,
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
    client = ApiClient(transport, key, sleep)
    runs = [fetch_checked(source, client, previous, log) for source in sources]
    fetcher = GpxFetcher(transport, sleep, monotonic)
    built = build_outputs(runs, previous, options.repo, state, fetcher, options.refresh_gpx, generated_at, log, monotonic)
    stats = apply(options.repo, built.index, built.course_docs, built.state_text, index_v2=built.index_v2)
    log(f"written: courses={stats.courses_written} deleted={stats.courses_deleted}")
    invalid = sum(run.fetched.invalid for run in runs if run.fetched is not None)
    for line in _summary(built, invalid, monotonic() - started):
        log(line)
    return commit_message(built), success_notice(built, invalid)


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
) -> int:
    options = parse_args(argv)
    log: Log = lambda line: print(line, file=out)  # noqa: E731
    keep = "이전 자료 유지"
    try:
        key = load_key(env, key_file)
        log = key_scrubber(key, out)
        message, notice = collect_once(options, key, transport, sleep, monotonic, now, log)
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
    )


if __name__ == "__main__":
    sys.exit(main())
