"""Scan Inbox 표준 CLI.

서브커맨드:
- init: 작업 폴더 및 설정 초기화
- scan: 입력 폴더 스캔, 백업, OCR, 제목 제안
- plan: 미리보기 (입력 무변경 보장, --json 지원, 사람이 읽는 출력에 OCR 본문 금지)
- apply: 승인 항목 최종 배치 및 입력 정리 (--approve-all 명시 플래그)
- rename: 검토 항목 이름 지정 및 승인
- hold: 항목 보류 처리
- undo: 최종본 되돌리기 및 원본 복구
- status: 상태 요약
- recover: 중단/장애 복구
- export-ledger: ledger.schema.json 호환 기록 출력
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

from scaninbox.config import (
    Config,
    ConfigError,
    app_data_dir,
    default_backup_dir,
    default_done_dir,
)
from scaninbox.contracts import OcrStatus, State
from scaninbox.journal import (
    IllegalTransition,
    JournalError,
    LockHeld,
    LockLost,
)
from scaninbox.ocr import OcrmypdfEngine
from scaninbox.pipeline import ApplyResult, Pipeline
from scaninbox.title import RuleTitleExtractor
from scaninbox import llm_title


def _create_title_extractor(args: argparse.Namespace):
    """제목 엔진 선택. 기본은 규칙. ``ollama`` 는 지정한 Ollama 서버(사용자 자신의 머신)에 첫 쪽 OCR 텍스트를 보낸다."""
    engine = getattr(args, "title_engine", None) or os.environ.get("SCANINBOX_TITLE_ENGINE") or "rule"
    if engine == "rule":
        return RuleTitleExtractor()
    if engine in ("ollama", "ollama-vision"):
        url = getattr(args, "ollama_url", None) or os.environ.get("SCANINBOX_OLLAMA_URL") or llm_title.DEFAULT_URL
        model = getattr(args, "ollama_model", None) or os.environ.get("SCANINBOX_OLLAMA_MODEL") or None
        return llm_title.OllamaTitleExtractor(url=url, model=model, vision=engine == "ollama-vision")
    raise ValueError(f"알 수 없는 제목 엔진: {engine!r} (rule, ollama, ollama-vision)")


def _create_pipeline(args: argparse.Namespace, create_dirs: bool = False) -> Pipeline:
    scan_dir = Path(args.input_dir).resolve() if args.input_dir else Path("./input").resolve()
    done_dir = Path(args.done_dir).resolve() if args.done_dir else default_done_dir(scan_dir)
    backup_dir = Path(args.backup_dir).resolve() if args.backup_dir else default_backup_dir(scan_dir)
    ws_hash = hashlib.sha256(str(scan_dir).encode("utf-8")).hexdigest()[:12]
    journal_path = app_data_dir() / f"journal_{ws_hash}.sqlite"
    cfg = Config.with_defaults(
        scan_dir=scan_dir,
        done_dir=done_dir,
        backup_dir=backup_dir,
        journal_path=journal_path,
    )
    engine = OcrmypdfEngine()
    title_ext = _create_title_extractor(args)
    return Pipeline(
        config=cfg,
        ocr_engine=engine,
        title_extractor=title_ext,
        create_dirs=create_dirs,
    )


def cmd_init(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=True)
    pipe.scan_dir.mkdir(parents=True, exist_ok=True)
    pipe.done_dir.mkdir(parents=True, exist_ok=True)
    pipe.backup_dir.mkdir(parents=True, exist_ok=True)
    print("Scan Inbox 초기화 완료:")
    print(f"  - 입력 폴더: {pipe.scan_dir}")
    print(f"  - 완료 폴더: {pipe.done_dir}")
    print(f"  - 백업 폴더: {pipe.backup_dir}")
    return 0


def cmd_scan(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=True)
    items = pipe.scan()
    w_count, w_sec, w_records = pipe.waiting_stable_info()
    if w_count > 0:
        print(
            f"스캔 완료: 총 {len(items)}건 발견 및 제안 생성, "
            f"안정화 대기 {w_count}건(약 {w_sec}초 후 다시 scan)"
        )
        for r in w_records:
            print(f"  [안정화대기] {r.input_rel} ({r.reason or '안정화 대기'})")
    else:
        print(f"스캔 완료: 총 {len(items)}건 발견 및 제안 생성")
    for item in items:
        status_tag = "검토필요" if item.needs_review else "승인가능"
        print(f"  [{status_tag}] {item.input_rel} -> {item.proposed_name}")
    return 0


def cmd_plan(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    items = pipe.plan()

    if args.json:
        out = []
        for it in items:
            out.append(
                {
                    "input": it.input_rel,
                    "original_sha256": it.original_sha256,
                    "proposed_name": it.proposed_name,
                    "ocr_status": it.ocr_status.value,
                    "needs_review": it.needs_review,
                    "title": it.title.title,
                    "doc_date": it.title.doc_date,
                    "evidence_page": it.title.evidence_page,
                    "warnings": it.warnings,
                }
            )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(f"=== 처리 계획 (총 {len(items)}건) ===")
    if not items:
        print("대기 중인 처리 항목이 없습니다.")
    else:
        for i, it in enumerate(items, 1):
            review_mark = "[검토 필요]" if it.needs_review else "[승인 대기]"
            print(f"\n{i}. {review_mark} {it.input_rel}")
            print(f"   원본 해시 : {it.original_sha256[:8]}...")
            print(f"   제안 파일명: {it.proposed_name}")
            print(f"   OCR 상태  : {it.ocr_status.value}")
            if it.title.doc_date:
                print(f"   문서 날짜 : {it.title.doc_date}")
            if it.title.evidence_page:
                print(f"   제목 근거 : p.{it.title.evidence_page}")
            if it.warnings:
                print(f"   주의 사항 : {', '.join(it.warnings)}")

    w_count, w_sec, w_records = pipe.waiting_stable_info()
    if w_count > 0:
        print(
            f"\n[안내] 안정화 대기 {w_count}건(약 {w_sec}초 후 다시 scan)이 있습니다. "
            f"대기 시간 경과 후 'scaninbox scan'을 다시 실행하십시오."
        )
        for r in w_records:
            print(f"  - {r.input_rel}: {r.reason or '안정화 대기'}")

    unproc = pipe.unprocessed_count()
    if unproc > 0:
        print(f"\n[안내] 아직 스캔되지 않은 신규 파일 {unproc}건이 대기 중입니다. 'scaninbox scan'으로 처리하십시오.")

    return 0


def cmd_apply(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=True)
    targets = args.files if args.files else None
    force_review = getattr(args, "force_review", False)
    if not targets and not args.approve_all and not force_review:
        print(
            "오류: 적용할 파일 목록을 지정하거나 --approve-all 또는 --force-review 플래그를 사용하십시오.",
            file=sys.stderr,
        )
        return 1

    res = pipe.apply(
        targets=targets,
        approve_all=args.approve_all,
        force_review=force_review,
    )
    if res.applied:
        print(f"적용 완료: {len(res.applied)}건 완료 폴더로 배치 및 입력 정리됨")
        for f in res.applied:
            print(f"  - {f}")
    if res.failed:
        print(f"적용 실패/제외: {len(res.failed)}건", file=sys.stderr)
        for f, reason in res.failed:
            print(f"  - {f}: {reason}", file=sys.stderr)

    return 0 if (res.applied or not res.failed) else 1


def cmd_retry(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    rec = pipe.retry(args.target)
    print(f"재시도 등록 완료: [{rec.state.value}] {rec.input_rel} (id={rec.id})")
    return 0


def cmd_rename(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    rec = pipe.rename(args.file, args.new_name)
    print(f"이름 지정 완료 및 승인: {rec.input_rel}")
    return 0


def cmd_hold(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    reason = args.reason or "사용자 보류 요청"
    rec = pipe.hold(args.file, reason=reason)
    print(f"보류 처리 완료: {rec.input_rel} (사유: {reason})")
    return 0


def cmd_undo(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    undone = pipe.undo(input_rel=args.file)
    print(f"되돌리기 완료: {len(undone)}건 원본 복구 및 완료 파일 삭제됨")
    for f in undone:
        print(f"  - {f}")
    failures = getattr(pipe, "last_undo_failures", [])
    if failures:
        print(f"되돌리기 실패: {len(failures)}건 (해당 항목은 COMPLETED 상태 그대로 유지됨)")
        for rel, reason in failures:
            print(f"  ! {rel}: {reason}")
        return 1
    return 0


def cmd_status(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    records = pipe.journal.list()
    w_count, w_sec, w_records = pipe.waiting_stable_info()
    print("=== Scan Inbox 상태 요약 ===")
    counts: dict[str, int] = {}
    for r in records:
        st = r.state.value if isinstance(r.state, State) else str(r.state)
        counts[st] = counts.get(st, 0) + 1

    print(f"총 등록 파일: {len(records)}건")
    for st, c in sorted(counts.items()):
        if st == State.WAITING_STABLE.value and w_count > 0:
            print(f"  - {st}: {c}건 (안정화 대기 {w_count}건(약 {w_sec}초 후 다시 scan))")
        else:
            print(f"  - {st}: {c}건")
    if w_count > 0:
        print(f"\n[안내] 안정화 대기 {w_count}건(약 {w_sec}초 후 다시 scan):")
        for r in w_records:
            print(f"  - {r.input_rel}: {r.reason or '안정화 대기'}")
    return 0


def cmd_recover(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    recovered = pipe.recover()
    print(f"복구 완료: {len(recovered)}건 복구됨")
    for f in recovered:
        print(f"  - {f}")
    return 0


def cmd_export_ledger(args: argparse.Namespace, pipeline: Optional[Pipeline] = None) -> int:
    pipe = pipeline or _create_pipeline(args, create_dirs=False)
    ledger = pipe.export_ledger(path=args.output)
    if not args.output:
        sys.stdout.write(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n")
    else:
        print(f"기록 저장 완료: {args.output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scaninbox",
        description="Scan Inbox: 스캔 PDF 보호, OCR 추출, 제목 제안, 승인 후 배치 CLI",
    )
    # 공통 옵션
    parser.add_argument("--input-dir", "-i", help="입력 스캔 폴더 경로")
    parser.add_argument("--done-dir", "-d", help="완료 최종본 폴더 경로")
    parser.add_argument("--backup-dir", "-b", help="원본 보관 백업 폴더 경로")
    parser.add_argument("--title-engine", choices=["rule", "ollama", "ollama-vision"],
                        help="제목 제안 엔진 (기본 rule. ollama 는 로컬 LLM 에 첫 쪽 OCR 텍스트를, ollama-vision 은 첫 쪽 "
                             "이미지를 먼저 보낸다. 환경변수 SCANINBOX_TITLE_ENGINE)")
    parser.add_argument("--ollama-url", help=f"Ollama 서버 주소 (기본 {llm_title.DEFAULT_URL}, 환경변수 SCANINBOX_OLLAMA_URL)")
    parser.add_argument("--ollama-model", help=f"Ollama 모델 (기본 {llm_title.DEFAULT_MODEL}, 이미지 모드 {llm_title.DEFAULT_VISION_MODEL}, "
                             "환경변수 SCANINBOX_OLLAMA_MODEL)")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # init
    p_init = subparsers.add_parser("init", help="작업 폴더 초기화")
    p_init.set_defaults(func=cmd_init)

    # scan
    p_scan = subparsers.add_parser("scan", help="입력 폴더 스캔 및 제안 생성")
    p_scan.set_defaults(func=cmd_scan)

    # plan
    p_plan = subparsers.add_parser("plan", help="처리 계획 미리보기 (입력 무변경)")
    p_plan.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    p_plan.set_defaults(func=cmd_plan)

    # apply
    p_apply = subparsers.add_parser("apply", help="승인 항목 확정 배치 및 입력 정리")
    p_apply.add_argument("files", nargs="*", help="적용할 파일 목록 (지정하지 않으면 승인 대기 항목 전체)")
    p_apply.add_argument(
        "--approve-all",
        action="store_true",
        help="검토 대기 항목 일괄 승인 및 적용 (--force-review 와 함께 쓰면 검토 필요 항목도 포함)",
    )
    p_apply.add_argument(
        "--force-review",
        action="store_true",
        help="검토 필요(needs_review) 항목 강제 승인 및 적용 (단독 실행 시 검토 필요 항목만 승인·적용, 파일 지정·--approve-all 과 병행 가능)",
    )
    p_apply.set_defaults(func=cmd_apply)

    # retry
    p_retry = subparsers.add_parser("retry", help="보류(HELD) 또는 실패(FAILED) 항목 재시도")
    p_retry.add_argument("target", help="재시도할 파일 상대경로 또는 저널 ID")
    p_retry.set_defaults(func=cmd_retry)

    # rename
    p_rename = subparsers.add_parser("rename", help="검토 항목 이름 지정 및 승인")
    p_rename.add_argument("file", help="대상 파일 상대경로")
    p_rename.add_argument("new_name", help="새 파일명 (확장자 포함 또는 제외)")
    p_rename.set_defaults(func=cmd_rename)

    # hold
    p_hold = subparsers.add_parser("hold", help="항목 보류 처리")
    p_hold.add_argument("file", help="대상 파일 상대경로")
    p_hold.add_argument("--reason", "-r", required=True, help="보류 사유")
    p_hold.set_defaults(func=cmd_hold)

    # undo
    p_undo = subparsers.add_parser("undo", help="완료 항목 되돌리기")
    p_undo.add_argument("file", nargs="?", help="되돌릴 파일 상대경로 (생략 시 전체 완료 파일)")
    p_undo.set_defaults(func=cmd_undo)

    # status
    p_status = subparsers.add_parser("status", help="상태 요약")
    p_status.set_defaults(func=cmd_status)

    # recover
    p_recover = subparsers.add_parser("recover", help="중단 및 장애 복구")
    p_recover.set_defaults(func=cmd_recover)

    # export-ledger
    p_ledger = subparsers.add_parser("export-ledger", help="reconcile 호환 ledger JSON 출력")
    p_ledger.add_argument("-o", "--output", help="출력 파일 경로 (생략 시 stdout)")
    p_ledger.set_defaults(func=cmd_export_ledger)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return args.func(args)
    except (
        ConfigError,
        IllegalTransition,
        LockHeld,
        LockLost,
        JournalError,
        ValueError,
        FileNotFoundError,
        FileExistsError,
        KeyError,
    ) as e:
        sys.stderr.write(f"오류: {e}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
