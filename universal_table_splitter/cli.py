"""命令行入口。

复用 ``core`` 的同一套逻辑，因此 GUI 与 CLI 的行为、校验与错误文案完全一致。
这让本项目可以进入批处理/自动化流程，也让核心逻辑拥有了最直接的端到端测试手段。
"""

from __future__ import annotations

import argparse
import contextlib
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .config import DEFAULT_CHUNK_SIZE, DEFAULT_NUM_FORMAT
from .core.deps import ensure_required
from .core.job import (
    Preflight,
    SplitJob,
    SplitResult,
    build_job,
    cleanup_files,
    preflight,
    run_split,
)
from .core.readers import is_supported, supported_extensions
from .core.writers import ConflictPolicy, export_formats
from .errors import AppError, CanceledByUser
from .i18n import SUPPORTED_LANGS, render_error, tr
from .logging_setup import make_console_encoding_safe, setup_logging
from .settings import Settings

_FULL_PROGRESS_PERCENT = 100


def build_parser(lang: str = "cn") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="table-splitter",
        description=tr("cli.description", lang),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("input", nargs="?", help=tr("cli.input", lang))
    parser.add_argument("-o", "--output", help=tr("cli.output", lang))
    parser.add_argument(
        "-n",
        "--rows",
        default=str(DEFAULT_CHUNK_SIZE),
        help=tr("cli.rows", lang),
    )
    parser.add_argument("-d", "--digits", default=DEFAULT_NUM_FORMAT, help=tr("cli.digits", lang))
    parser.add_argument(
        "-f",
        "--format",
        dest="export_format",
        choices=sorted(export_formats()),
        help=tr("cli.format", lang),
    )
    parser.add_argument("--sheet", help=tr("cli.sheet", lang))
    parser.add_argument("--no-fidelity", action="store_true", help=tr("cli.no_fidelity", lang))
    parser.add_argument(
        "--escape-formulas", action="store_true", help=tr("cli.escape_formulas", lang)
    )
    parser.add_argument(
        "--overwrite",
        choices=[policy.value for policy in ConflictPolicy],
        default=ConflictPolicy.OVERWRITE.value,
        help=tr("cli.overwrite", lang),
    )
    parser.add_argument("--stream", action="store_true", help=tr("cli.stream", lang))
    parser.add_argument(
        "--clean-partial",
        action="store_true",
        help=tr("cli.clean_partial", lang),
    )
    parser.add_argument(
        "--lang",
        choices=SUPPORTED_LANGS,
        default=Settings.load().lang,
        help=tr("cli.lang", lang),
    )
    parser.add_argument("-q", "--quiet", action="store_true", help=tr("cli.quiet", lang))
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def _build_job(args: argparse.Namespace) -> SplitJob:
    input_path = Path(str(args.input)).expanduser()
    if not input_path.exists():
        raise AppError("err.file_missing", path=str(input_path))
    if not is_supported(input_path):
        raise AppError(
            "err.invalid_file",
            exts=", ".join(supported_extensions()),
        )
    return build_job(
        input_path,
        output_dir=Path(args.output) if args.output else None,
        chunk_size=args.rows,
        digits=args.digits,
        export_format=args.export_format,
        sheet=args.sheet,
        fidelity=not args.no_fidelity,
        escape_formulas=args.escape_formulas,
        conflict_policy=ConflictPolicy(args.overwrite),
        force_stream=args.stream,
    )


def _detect_lang(arguments: Sequence[str], default: str) -> str:
    """从原始参数中提前提取 --lang，供帮助文本与 argparse 使用。"""
    lang = default
    for index, argument in enumerate(arguments):
        if argument == "--lang" and index + 1 < len(arguments):
            lang = arguments[index + 1]
        elif argument.startswith("--lang="):
            lang = argument.split("=", 1)[1]
    return lang


def _print_preflight_notices(job: SplitJob, report: Preflight, lang: str, quiet: bool) -> None:
    if quiet:
        return
    if report.file_count is not None and report.file_count > 1:
        print(tr("cli.files_planned", lang, count=report.file_count), file=sys.stderr)
    if not report.total_known:
        print(tr("cli.unknown_total_warning", lang), file=sys.stderr)
    if job.conflict_policy is ConflictPolicy.OVERWRITE and not report.conflicts_known:
        print(tr("cli.conflicts_unknown_warning", lang), file=sys.stderr)
    if report.conflicts and job.conflict_policy is ConflictPolicy.OVERWRITE:
        print(
            tr("cli.overwrite_warning", lang, count=len(report.conflicts)),
            file=sys.stderr,
        )


def _execute_job(
    job: SplitJob,
    *,
    lang: str,
    quiet: bool,
    clean_partial: bool,
    cancel: threading.Event,
    reporter: _ProgressReporter | None,
    log_file: Path,
) -> tuple[SplitResult | None, int]:
    report: Preflight | None = None
    try:
        report = preflight(job, cancel=cancel)
        _print_preflight_notices(job, report, lang, quiet)
        # 所有权转移给 run_split，避免二次读取
        handle, report.handle = report.handle, None
        result = run_split(
            job,
            on_progress=reporter.feed if reporter else None,
            cancel=cancel,
            source=handle,
        )
    except CanceledByUser as exc:
        partial = exc.partial
        count = len(partial.files) if partial else 0
        print(tr("cli.canceled", lang, count=count), file=sys.stderr)
        if clean_partial and partial:
            cleanup_files(partial.created_files)
        return None, 130
    except AppError as exc:
        print(render_error(exc, lang), file=sys.stderr)
        if clean_partial:
            cleanup_files(exc.partial_files)
        print(tr("cli.log_hint", lang, path=log_file), file=sys.stderr)
        return None, 2
    except Exception as exc:  # pragma: no cover - 兜底
        print(render_error(exc, lang), file=sys.stderr)
        print(tr("cli.log_hint", lang, path=log_file), file=sys.stderr)
        return None, 1
    finally:
        if report is not None:
            report.close()
    return result, 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(argv) if argv is not None else sys.argv[1:]
    make_console_encoding_safe()
    # 先探测 lang 以决定帮助文本语言
    settings = Settings.load()
    pre_lang = _detect_lang(arguments, settings.lang)
    parser = build_parser(pre_lang)
    args = parser.parse_args(arguments)
    lang = args.lang
    log_file = setup_logging()

    try:
        ensure_required()
        job = _build_job(args)
    except AppError as exc:
        print(render_error(exc, lang), file=sys.stderr)
        return 2

    cancel = threading.Event()

    def _on_sigint(_signum, frame):  # pragma: no cover - 依赖真实信号
        print("", file=sys.stderr)
        cancel.set()

    # 非主线程等场景无法安装信号处理器，忽略即可（此时用 Ctrl+C 会直接终止进程）
    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, _on_sigint)

    reporter = None if args.quiet else _ProgressReporter(lang)
    result, code = _execute_job(
        job,
        lang=lang,
        quiet=args.quiet,
        clean_partial=args.clean_partial,
        cancel=cancel,
        reporter=reporter,
        log_file=log_file,
    )
    if result is None:
        return code
    if reporter:
        reporter.finish()
    if not args.quiet:
        print(
            tr(
                "cli.done",
                lang,
                count=len(result.files),
                rows=f"{result.rows:,}",
                seconds=f"{result.elapsed_s:.1f}",
            )
        )
    return 0


class _ProgressReporter:
    """按 5% 步进输出进度，避免刷屏。"""

    def __init__(self, lang: str, step: int = 5) -> None:
        self.lang = lang
        self.step = step
        self._last = -step
        self._files = 0

    def feed(self, event) -> None:
        self._files = event.index
        if not event.total_rows:
            return
        percent = min(int(event.rows_written * 100 / event.total_rows), 100)
        if percent >= self._last + self.step:
            self._last = percent - percent % self.step
            print(
                tr(
                    "cli.progress",
                    self.lang,
                    percent=self._last,
                    rows=f"{event.rows_written:,}",
                    files=self._files,
                ),
                file=sys.stderr,
            )

    def finish(self) -> None:
        if self._last < _FULL_PROGRESS_PERCENT:
            self._last = _FULL_PROGRESS_PERCENT


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
