"""任务编排：参数校验、预检、执行、进度回调与协作式取消。

这是核心层唯一的"入口函数" ``run_split``：不 import Qt，
UI 与 CLI 都通过它驱动业务，因此可以被单元测试完整覆盖。
"""

from __future__ import annotations

import csv
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from ..config import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_EXPORT_FORMAT,
    DEFAULT_NUM_FORMAT,
    MAX_CHUNK_SIZE,
    MAX_NUM_DIGITS,
    MIN_CHUNK_SIZE,
    MIN_NUM_DIGITS,
    PROGRESS_MIN_INTERVAL_S,
)
from ..errors import AppError, CanceledByUser, FileFormatError, OutputError, ValidationError
from ..logging_setup import safe_log_path
from .plan import (
    build_output_name,
    chunk_count,
    format_suffix,
    guess_output_dir,
    parse_chunk_size,
    parse_num_format,
)
from .readers import (
    CancelToken,
    ReadOptions,
    SourceInfo,
    TableSource,
    export_formats_for,
    is_supported,
    open_table,
)
from .writers import (
    EXPORT_FORMATS,
    ConflictPolicy,
    ExportSpec,
    get_spec,
    resolve_conflict,
    translate_os_error,
    write_chunk,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SplitJob:
    """一次分割任务的完整描述。不可变，便于跨线程安全传递。"""

    input_path: Path
    output_dir: Path
    chunk_size: int = DEFAULT_CHUNK_SIZE
    digits: int = len("001")
    export_format: str = DEFAULT_EXPORT_FORMAT
    sheet: str | None = None
    fidelity: bool = True
    escape_formulas: bool = False
    conflict_policy: ConflictPolicy = ConflictPolicy.OVERWRITE
    total_rows: int | None = None
    force_stream: bool = False

    @property
    def base_name(self) -> str:
        return self.input_path.stem

    @property
    def read_options(self) -> ReadOptions:
        return ReadOptions(
            fidelity=self.fidelity,
            sheet=self.sheet,
            force_stream=self.force_stream,
        )

    def output_name(self, index: int) -> str:
        spec = get_spec(self.export_format)
        return build_output_name(self.base_name, format_suffix(index, self.digits), spec.ext)

    def output_path(self, index: int) -> Path:
        return self.output_dir / self.output_name(index)


def build_job(
    input_path: Path,
    *,
    output_dir: Path | None = None,
    chunk_size: str = str(DEFAULT_CHUNK_SIZE),
    digits: str = DEFAULT_NUM_FORMAT,
    export_format: str | None = None,
    sheet: str | None = None,
    fidelity: bool = True,
    escape_formulas: bool = False,
    conflict_policy: ConflictPolicy = ConflictPolicy.OVERWRITE,
    force_stream: bool = False,
) -> SplitJob:
    """从用户原始输入构造任务，统一 CLI 与 GUI 的默认值、解析与参数校验。"""
    resolved_input = input_path.expanduser()
    resolved_output = (
        output_dir.expanduser() if output_dir is not None else guess_output_dir(resolved_input)
    )
    return SplitJob(
        input_path=resolved_input,
        output_dir=resolved_output,
        chunk_size=parse_chunk_size(chunk_size),
        digits=parse_num_format(digits),
        export_format=export_format or export_formats_for(resolved_input)[0],
        sheet=sheet,
        fidelity=fidelity,
        escape_formulas=escape_formulas,
        conflict_policy=conflict_policy,
        force_stream=force_stream,
    )


@dataclass(frozen=True)
class ProgressEvent:
    index: int
    rows_written: int
    total_rows: int | None
    path: Path


@dataclass(frozen=True)
class SplitResult:
    files: tuple[Path, ...]
    rows: int
    elapsed_s: float
    canceled: bool = False
    source: SourceInfo | None = None
    created_files: tuple[Path, ...] = ()


@dataclass
class Preflight:
    """执行前的预检结果，用于"文件数量"与"覆盖冲突"确认。

    ``handle`` 是预检阶段已经打开的数据源：把它交给 ``run_split``，
    可以避免"预检读一遍、执行再读一遍"的重复 I/O（对 30MB CSV 省掉约 3 秒，
    对需要全量载入的格式省掉一整次载入）。

    所有权约定：``handle`` 交给 ``run_split`` 后由 ``run_split`` 负责关闭；
    若决定不执行，必须显式调用 ``close()``。
    """

    job: SplitJob
    total_rows: int | None
    file_count: int | None
    conflicts: tuple[Path, ...]
    source: SourceInfo
    handle: TableSource | None = None
    conflicts_known: bool = True

    @property
    def total_known(self) -> bool:
        """行数是否已知；未知时 ``file_count`` 也为 ``None``，不能当作 0 处理。"""
        return self.total_rows is not None

    def close(self) -> None:
        """释放仍在手中的数据源。"""
        if self.handle is None:
            return
        handle = self.handle
        self.handle = None
        handle.close()


# --------------------------------------------------------------------------- 校验


def _output_errors(output_dir: Path) -> list[AppError]:
    """校验输出目录：目录本身没问题时，退化为检查"最近的存在祖先"是否可写。

    这样既能接受 ``out/a/b`` 这种还不存在的多级目录（执行时会 ``mkdir(parents=True)``），
    也能提前拦住"路径中间夹着一个文件"这类必然失败的情况。
    """
    probe = output_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.is_dir():
        return [OutputError("err.output_not_dir", path=str(probe))]
    if not os.access(probe, os.W_OK):
        return [OutputError("err.output_not_writable", path=str(probe))]
    return []


def collect_errors(job: SplitJob, *, check_output: bool = True) -> list[AppError]:
    """纯校验：收集全部问题，不做任何 UI 副作用，便于测试与批量调用。"""
    errors: list[AppError] = []
    path = job.input_path
    if not str(path).strip():
        errors.append(FileFormatError("err.invalid_file"))
    elif not path.exists():
        errors.append(AppError("err.file_missing", path=str(path)))
    elif not path.is_file():
        errors.append(AppError("err.not_a_file", path=str(path)))
    elif not is_supported(path):
        errors.append(FileFormatError("err.invalid_file"))

    if not (MIN_CHUNK_SIZE <= job.chunk_size <= MAX_CHUNK_SIZE):
        errors.append(
            ValidationError("err.invalid_chunk_size", min=MIN_CHUNK_SIZE, max=MAX_CHUNK_SIZE)
        )
    if not (MIN_NUM_DIGITS <= job.digits <= MAX_NUM_DIGITS):
        errors.append(ValidationError("err.invalid_number", min=MIN_NUM_DIGITS, max=MAX_NUM_DIGITS))
    if job.export_format not in EXPORT_FORMATS:
        errors.append(AppError("err.invalid_export_format", fmt=job.export_format))
    if check_output:
        errors.extend(_output_errors(job.output_dir))
    return errors


def validate_job(job: SplitJob) -> None:
    errors = collect_errors(job)
    if errors:
        raise errors[0]


# --------------------------------------------------------------------------- 预检


def _scan_existing_outputs(job: SplitJob) -> tuple[Path, ...] | None:
    """总数未知时按输出命名模式扫描既有目标；目录无法枚举时返回 None（无法判定）。"""
    try:
        entries = list(job.output_dir.iterdir())
    except FileNotFoundError:
        return ()
    except OSError:
        logger.warning(
            "failed to scan output directory %s", safe_log_path(job.output_dir), exc_info=True
        )
        return None
    prefix = f"{job.base_name}_"
    ext = get_spec(job.export_format).ext
    folded_prefix = prefix.casefold()
    folded_ext = ext.casefold()
    found: list[tuple[int, Path]] = []
    for entry in entries:
        name = entry.name
        folded = name.casefold()
        if not (folded.startswith(folded_prefix) and folded.endswith(folded_ext)):
            continue
        middle = name[len(prefix) : len(name) - len(ext)]
        if not middle.isascii() or not middle.isdigit():
            continue
        index = int(middle)
        if index < 1 or format_suffix(index, job.digits) != middle:
            continue
        found.append((index, entry))
    found.sort(key=lambda item: item[0])
    return tuple(path for _, path in found)


def preflight(
    job: SplitJob, *, cancel: CancelToken | None = None, keep_open: bool = True
) -> Preflight:
    """打开数据源统计行数，并算出输出文件数量与已存在的同名文件。

    默认保留已打开的数据源（``keep_open=True``），交给 ``run_split`` 复用，
    从而只读一遍文件。若调用方不打算继续执行，需要自行 ``close()``。
    """
    validate_job(job)
    source = open_table(job.input_path, job.read_options, cancel)
    try:
        info: SourceInfo = source.info
        total: int | None = info.total_rows
        conflicts: tuple[Path, ...] = ()
        file_count: int | None = None
        conflicts_known = True
        if total is None:
            # 总数未知时不能把 file_count 当作 0；按命名模式找出可能被覆盖的既有文件。
            if job.conflict_policy is ConflictPolicy.OVERWRITE:
                scanned = _scan_existing_outputs(job)
                if scanned is None:
                    conflicts_known = False
                else:
                    conflicts = scanned
        elif total > 0:
            file_count = chunk_count(total, job.chunk_size)
            if job.conflict_policy is ConflictPolicy.OVERWRITE:
                conflicts = tuple(
                    path
                    for index in range(1, file_count + 1)
                    if (path := job.output_path(index)).exists()
                )
        else:
            file_count = 0
    except BaseException:
        source.close()
        raise
    handle: TableSource | None
    if keep_open:
        handle = source
    else:
        source.close()
        handle = None
    return Preflight(
        job=job,
        total_rows=total,
        file_count=file_count,
        conflicts=conflicts,
        source=info,
        handle=handle,
        conflicts_known=conflicts_known,
    )


# --------------------------------------------------------------------------- 执行


def run_split(
    job: SplitJob,
    *,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel: CancelToken | None = None,
    source: TableSource | None = None,
) -> SplitResult:
    """执行分割。

    - ``cancel``：任意带 ``is_set()`` 的对象（如 ``threading.Event``），
      在分块边界检查，命中即抛 ``CanceledByUser``（携带已完成的部分结果）；
    - ``source``：可选的已打开数据源（通常来自 ``Preflight.handle``），
      传入时由本函数负责关闭，避免重复读取；留空则自行打开；
    - 取消是**协作式**的：写入是原子的，因此不会留下半写的文件。
    """
    started = time.perf_counter()
    try:
        spec = _prepare_output(job)
        if source is None:
            source = open_table(job.input_path, job.read_options, cancel)
        info = source.info
        result = _split_chunks(
            job,
            source,
            spec,
            on_progress=on_progress,
            cancel=cancel,
            started=started,
            info=info,
        )
        logger.info("split finished: %d files, %d rows", len(result.files), result.rows)
    except Exception as exc:
        app = _translate_read_error(exc, job)
        if app is None:
            raise
        raise app from exc
    else:
        return result
    finally:
        if source is not None:
            source.close()


@dataclass
class _RunAccumulator:
    written: list[Path] = field(default_factory=list)
    created: list[Path] = field(default_factory=list)
    overwritten: list[Path] = field(default_factory=list)
    rows: int = 0
    index: int = 0


def _prepare_output(job: SplitJob) -> ExportSpec:
    validate_job(job)
    spec = get_spec(job.export_format)
    try:
        job.output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise translate_os_error(exc, job.output_dir) from exc
    return spec


def _split_chunks(
    job: SplitJob,
    source: TableSource,
    spec: ExportSpec,
    *,
    on_progress: Callable[[ProgressEvent], None] | None,
    cancel: CancelToken | None,
    started: float,
    info: SourceInfo,
) -> SplitResult:
    acc = _RunAccumulator()
    total = job.total_rows if job.total_rows is not None else info.total_rows
    try:
        _write_chunks(
            job,
            source,
            spec,
            total=total,
            on_progress=on_progress,
            cancel=cancel,
            acc=acc,
        )
    except AppError as exc:
        _attach_partial(exc, acc)
        raise
    except Exception as exc:
        app = _translate_read_error(exc, job)
        if app is None:
            raise
        _attach_partial(app, acc)
        raise app from exc
    # 迭代器在检查到取消后会直接停止产出，因此循环退出后必须再判一次，
    # 否则"取消"会被当成"正常完成"，界面会报告成功。
    if cancel is not None and cancel.is_set():
        raise CanceledByUser(_partial(acc.written, acc.created, acc.rows, started, info))
    if acc.index == 0:
        raise AppError("err.empty_table")
    if on_progress is not None:
        on_progress(ProgressEvent(acc.index, acc.rows, total, acc.written[-1]))
    return SplitResult(
        tuple(acc.written),
        acc.rows,
        time.perf_counter() - started,
        False,
        info,
        tuple(acc.created),
    )


def _write_chunks(
    job: SplitJob,
    source: TableSource,
    spec: ExportSpec,
    *,
    total: int,
    on_progress: Callable[[ProgressEvent], None] | None,
    cancel: CancelToken | None,
    acc: _RunAccumulator,
) -> None:
    last_emit = 0.0
    for chunk in source.iter_chunks(job.chunk_size, cancel=cancel):
        if cancel is not None and cancel.is_set():
            break
        acc.index += 1
        target, existed = _write_chunk_file(job, spec, chunk, acc.index)
        acc.written.append(target)
        if existed:
            acc.overwritten.append(target)
        else:
            acc.created.append(target)
        acc.rows += len(chunk)
        now = time.perf_counter()
        if on_progress is not None and now - last_emit >= PROGRESS_MIN_INTERVAL_S:
            last_emit = now
            on_progress(ProgressEvent(acc.index, acc.rows, total, target))


def _write_chunk_file(
    job: SplitJob, spec: ExportSpec, chunk: pd.DataFrame, index: int
) -> tuple[Path, bool]:
    target = resolve_conflict(job.output_path(index), job.conflict_policy)
    existed = target.exists()
    try:
        write_chunk(chunk, target, spec, escape_formulas=job.escape_formulas)
    except OSError as exc:
        raise translate_os_error(exc, target) from exc
    return target, existed


def _attach_partial(error: AppError, acc: _RunAccumulator) -> AppError:
    error.partial_files = tuple(acc.created)
    error.overwritten_files = tuple(acc.overwritten)
    return error


def _translate_read_error(exc: BaseException, job: SplitJob) -> AppError | None:
    if isinstance(exc, csv.Error):
        return AppError("err.read_failed", message=str(exc))
    if isinstance(exc, MemoryError):
        logger.exception("out of memory while splitting")
        return AppError("err.out_of_memory")
    if isinstance(exc, UnicodeDecodeError):
        return AppError("err.encoding", path=str(job.input_path))
    if isinstance(exc, pd.errors.EmptyDataError):
        return AppError("err.empty_table")
    if isinstance(exc, pd.errors.ParserError):
        return AppError("err.read_failed", message=str(exc))
    if isinstance(exc, OSError):
        return AppError("err.read_failed", message=exc.strerror or str(exc))
    return None


def _partial(
    written: Sequence[Path],
    created: Sequence[Path],
    rows: int,
    started: float,
    info: SourceInfo | None,
) -> SplitResult:
    return SplitResult(
        tuple(written), rows, time.perf_counter() - started, True, info, tuple(created)
    )


def cleanup_files(paths: Sequence[Path]) -> int:
    """删除指定文件，返回实际删除的数量（用于清理未完成任务的产物）。"""
    removed = 0
    for path in paths:
        if not path.exists():
            continue
        try:
            path.unlink()
            removed += 1
            logger.info("removed partial output %s", safe_log_path(path))
        except OSError:
            logger.warning("failed to remove %s", safe_log_path(path), exc_info=True)
    return removed
