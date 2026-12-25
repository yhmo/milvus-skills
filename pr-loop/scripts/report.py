#!/usr/bin/env python3
"""Create and safely update timestamped pr-loop Markdown reports."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HEADER = "| PR URL | Status | Comments (before->after) | Required CI (before->after) | Round | Head SHA |\n|---|---|---|---:|---:|---|\n"
COMPLETE_MARKER = "<!-- pr-loop: complete -->"
INCOMPLETE_MARKER = "<!-- pr-loop: incomplete -->"
REPORT_PATTERN = re.compile(r"^prloop_\d{8}_\d{6}(?:_\d+)?\.md$")
STATUSES = {"clean", "comments", "ci", "ci-running", "both", "draft", "pending"}
BLOCKING_STATUSES = {"comments", "ci", "ci-running", "both", "pending"}
PRLOOP_STATUS_VALUES = {"pending", "converged", "needs-human"}
COUNT_PATTERN = re.compile(r"^\d+->\d+$")


def escape_cell(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", "<br>")
        .strip()
    )


def unescape_cell(value: str) -> str:
    return value.replace("\\|", "|").replace("\\\\", "\\").replace("<br>", " ")


def validate_input(url: str, status: str, comments: str, ci: str, round_: int, head_sha: str) -> None:
    if not url.strip():
        raise SystemExit("error: url must be non-empty")
    if status not in STATUSES:
        raise SystemExit(f"error: unsupported status: {status}")
    if not COUNT_PATTERN.fullmatch(comments):
        raise SystemExit(f"error: comments must match 'n->n': {comments}")
    if not COUNT_PATTERN.fullmatch(ci):
        raise SystemExit(f"error: ci must match 'n->n': {ci}")
    if round_ < 0:
        raise SystemExit("error: round must be non-negative")
    if not re.fullmatch(r"[0-9a-f]{7,40}", head_sha):
        raise SystemExit(f"error: invalid head sha: {head_sha}")


def validate_report_path(report: Path) -> None:
    if not report.is_file():
        raise SystemExit(f"error: report does not exist: {report}")
    if report.is_symlink():
        raise SystemExit(f"error: refusing to modify symlink report: {report}")


def read_report(report: Path) -> list[str]:
    validate_report_path(report)
    lines = report.read_text(encoding="utf-8").splitlines(keepends=True)
    expected_header = HEADER.splitlines(keepends=True)
    if len(lines) < 2 or lines[:2] != expected_header:
        raise SystemExit(f"error: report header is invalid: {report}")
    return lines


def is_complete(lines: list[str]) -> bool:
    return any(line.rstrip("\r\n") == COMPLETE_MARKER for line in lines)


def is_incomplete(lines: list[str]) -> bool:
    return any(line.rstrip("\r\n") == INCOMPLETE_MARKER for line in lines)


def split_data_rows(lines: list[str]) -> list[tuple[list[str], int]]:
    rows: list[tuple[list[str], int]] = []
    for line_number, line in enumerate(lines[2:], start=3):
        stripped = line.rstrip("\r\n")
        if not stripped or stripped in {COMPLETE_MARKER, INCOMPLETE_MARKER}:
            continue
        fields = re.split(r"(?<!\\)\|", stripped)
        if len(fields) != 8 or fields[0] != "" or fields[-1] != "":
            raise SystemExit(f"error: invalid report row at line {line_number}")
        cells = [field.strip() for field in fields[1:7]]
        if any(not cell for cell in cells):
            raise SystemExit(f"error: empty report cell at line {line_number}")
        rows.append((cells, line_number))
    return rows


def row_line(url: str, status: str, comments: str, ci: str, round_: int, head_sha: str) -> str:
    return f"| {escape_cell(url)} | {escape_cell(status)} | {escape_cell(comments)} | {escape_cell(ci)} | {round_} | {escape_cell(head_sha)} |\n"


def write_atomic(report: Path, lines: list[str]) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=f".{report.name}.", dir=report.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, report)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def append_row(report: Path, url: str, status: str, comments: str, ci: str, round_: int, head_sha: str) -> None:
    validate_input(url, status, comments, ci, round_, head_sha)
    lines = read_report(report)
    if is_complete(lines):
        raise SystemExit("error: report is finalized")
    url_cell = escape_cell(url)
    for cells, line_number in split_data_rows(lines):
        if cells[0] == url_cell:
            raise SystemExit(f"error: PR URL already exists at line {line_number}: {url}")
    row = row_line(url, status, comments, ci, round_, head_sha)
    if lines and lines[-1].rstrip("\r\n") == INCOMPLETE_MARKER:
        lines.insert(-1, row)
        write_atomic(report, lines)
    else:
        with report.open("a", encoding="utf-8") as handle:
            handle.write(row)
            handle.flush()
            os.fsync(handle.fileno())


def replace_row(report: Path, url: str, status: str, comments: str, ci: str, round_: int, head_sha: str) -> None:
    validate_input(url, status, comments, ci, round_, head_sha)
    lines = read_report(report)
    if is_complete(lines):
        raise SystemExit("error: report is finalized")
    url_cell = escape_cell(url)
    replacement = row_line(url, status, comments, ci, round_, head_sha)
    replaced = False
    for index, line in enumerate(lines[2:], start=2):
        stripped = line.rstrip("\r\n")
        if not stripped or stripped in {COMPLETE_MARKER, INCOMPLETE_MARKER}:
            continue
        rows = split_data_rows([HEADER, "", line])
        if rows[0][0][0] == url_cell:
            lines[index] = replacement
            replaced = True
            break
    if not replaced:
        if lines and lines[-1].rstrip("\r\n") == INCOMPLETE_MARKER:
            lines.insert(-1, replacement)
        else:
            lines.append(replacement)
    write_atomic(report, lines)


def remove_row(report: Path, url: str) -> None:
    lines = read_report(report)
    if is_complete(lines):
        raise SystemExit("error: report is finalized")
    url_cell = escape_cell(url)
    kept: list[str] = []
    removed = False
    for index, line in enumerate(lines):
        if index >= 2:
            stripped = line.rstrip("\r\n")
            if stripped and stripped not in {COMPLETE_MARKER, INCOMPLETE_MARKER}:
                rows = split_data_rows([HEADER, "", line])
                if rows[0][0][0] == url_cell:
                    removed = True
                    continue
        kept.append(line)
    if not removed:
        raise SystemExit(f"error: PR URL does not exist: {url}")
    write_atomic(report, kept)


def new_report(output_dir: Path | None = None) -> Path:
    output_dir = output_dir.resolve() if output_dir is not None else Path.cwd()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"prloop_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    path = output_dir / f"{stem}.md"
    suffix = 1
    while path.exists():
        path = output_dir / f"{stem}_{suffix}.md"
        suffix += 1
    path.write_text(HEADER + INCOMPLETE_MARKER + "\n", encoding="utf-8")
    return path.resolve()


def resume_report(output_dir: Path | None = None) -> Path:
    search_dir = output_dir.resolve() if output_dir is not None else Path.cwd()
    candidates = sorted(
        (path for path in search_dir.glob("prloop_*.md") if REPORT_PATTERN.fullmatch(path.name)),
        key=lambda path: path.name,
        reverse=True,
    )
    for report in candidates:
        try:
            lines = read_report(report)
        except SystemExit:
            continue
        if is_incomplete(lines):
            return report.resolve()
    return new_report(output_dir)


def finalize_report(report: Path) -> None:
    lines = read_report(report)
    if is_complete(lines):
        return
    if is_incomplete(lines):
        lines = [
            COMPLETE_MARKER + "\n" if line.rstrip("\r\n") == INCOMPLETE_MARKER else line
            for line in lines
        ]
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(COMPLETE_MARKER + "\n")
    write_atomic(report, lines)


def compute_status(report: Path, override: str | None = None) -> str:
    """Return the convergence signal: 'pending' | 'converged' | 'needs-human'."""
    if override:
        value = str(override).strip().lower()
        if value not in PRLOOP_STATUS_VALUES:
            raise SystemExit(
                f"error: --override must be one of {sorted(PRLOOP_STATUS_VALUES)}"
            )
        return value
    lines = read_report(report)
    rows = split_data_rows(lines)
    blocking = [
        unescape_cell(cells[1])
        for cells, _line_number in rows
        if unescape_cell(cells[1]) != "draft"
    ]
    if not blocking or all(status == "clean" for status in blocking):
        return "converged"
    return "pending"


def list_rows(report: Path, as_json: bool) -> list[dict[str, Any]]:
    lines = read_report(report)
    rows: list[dict[str, Any]] = []
    for cells, line_number in split_data_rows(lines):
        rows.append(
            {
                "url": unescape_cell(cells[0]),
                "status": unescape_cell(cells[1]),
                "comments": unescape_cell(cells[2]),
                "ci": unescape_cell(cells[3]),
                "round": int(cells[4]),
                "head_sha": unescape_cell(cells[5]),
                "line": line_number,
            }
        )
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, sort_keys=True))
    else:
        for row in rows:
            print(
                "\t".join(
                    str(row[key])
                    for key in ("url", "status", "comments", "ci", "round", "head_sha")
                )
            )
    return rows


def nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("round must be non-negative")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    new_parser = subparsers.add_parser("new")
    new_parser.add_argument("--output-dir", type=Path, default=None)
    resume_parser = subparsers.add_parser("resume")
    resume_parser.add_argument("--output-dir", type=Path, default=None)

    add_parser = subparsers.add_parser("add")
    add_parser.add_argument("--report", type=Path, required=True)
    add_parser.add_argument("--url", required=True)
    add_parser.add_argument("--status", required=True)
    add_parser.add_argument("--comments", required=True)
    add_parser.add_argument("--ci", required=True)
    add_parser.add_argument("--round", type=nonnegative_int, required=True)
    add_parser.add_argument("--head-sha", required=True)

    replace_parser = subparsers.add_parser("replace")
    replace_parser.add_argument("--report", type=Path, required=True)
    replace_parser.add_argument("--url", required=True)
    replace_parser.add_argument("--status", required=True)
    replace_parser.add_argument("--comments", required=True)
    replace_parser.add_argument("--ci", required=True)
    replace_parser.add_argument("--round", type=nonnegative_int, required=True)
    replace_parser.add_argument("--head-sha", required=True)

    remove_parser = subparsers.add_parser("remove")
    remove_parser.add_argument("--report", type=Path, required=True)
    remove_parser.add_argument("--url", required=True)

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--report", type=Path, required=True)
    list_parser.add_argument("--json", action="store_true")

    finalize_parser = subparsers.add_parser("finalize")
    finalize_parser.add_argument("--report", type=Path, required=True)

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--report", type=Path, required=True)
    status_parser.add_argument(
        "--override",
        help="force pending|converged|needs-human instead of computing it from the report",
    )

    args = parser.parse_args()
    if args.command == "new":
        print(new_report(args.output_dir))
    elif args.command == "resume":
        print(resume_report(args.output_dir))
    elif args.command == "add":
        append_row(args.report, args.url, args.status, args.comments, args.ci, args.round, args.head_sha)
    elif args.command == "replace":
        replace_row(args.report, args.url, args.status, args.comments, args.ci, args.round, args.head_sha)
    elif args.command == "remove":
        remove_row(args.report, args.url)
    elif args.command == "list":
        list_rows(args.report, args.json)
    elif args.command == "finalize":
        finalize_report(args.report)
    elif args.command == "status":
        print(f"PRLOOP_STATUS: {compute_status(args.report, args.override)}")


if __name__ == "__main__":
    main()
