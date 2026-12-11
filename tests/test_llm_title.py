"""llm_title.OllamaTitleExtractor 시험. 가짜 Ollama 서버(로컬 스레드)로 응답을 흉내 낸다. 문장은 모두 가상."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from scaninbox import cli
from scaninbox.llm_title import (LLM_REASON, VISION_REASON, OllamaTitleExtractor, date_supported, date_valid,
                                  same_title, title_plausible, title_supported)
from scaninbox.pathsafe import sanitize_component
from scaninbox.title import RuleTitleExtractor

PAGE = "가 상 시 설 종 합 계 획 수 정 보 완 추 진 상 황 보 고 | QX ol\n작성 2026. 3. 5.\n가상 본문 내용\n"


class _Fake:
    answer: object = None
    requests: list = []


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        _Fake.requests.append(json.loads(self.rfile.read(n)))
        body = json.dumps({"response": _Fake.answer if isinstance(_Fake.answer, str)
                           else json.dumps(_Fake.answer, ensure_ascii=False)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Fake.requests = []
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _ex(url):
    return OllamaTitleExtractor(url=url, model="fake", timeout_s=5)


def test_supported_title_replaces_rule_title_and_is_flagged(server):
    _Fake.answer = {"title": "가상 시설 종합계획 수정 보완 추진 상황보고", "date": "2026-03-05", "confidence": "high"}
    p = _ex(server).propose(None, [PAGE])
    assert p.title == "가상 시설 종합계획 수정 보완 추진 상황보고"
    assert p.doc_date == "2026-03-05"
    assert LLM_REASON in p.review_reasons
    assert _Fake.requests[0]["model"] == "fake" and len(_Fake.requests[0]["prompt"]) < 2500


def test_invented_title_is_rejected(server):
    _Fake.answer = {"title": "전혀 다른 연간 예산 편성 지침", "date": None, "confidence": "high"}
    p = _ex(server).propose(None, [PAGE])
    rule = RuleTitleExtractor().propose(None, [PAGE])
    assert p.title == rule.title and LLM_REASON not in p.review_reasons


def test_low_confidence_falls_back(server):
    _Fake.answer = {"title": "가상 시설 종합계획", "date": None, "confidence": "low"}
    assert LLM_REASON not in _ex(server).propose(None, [PAGE]).review_reasons


def test_invented_date_is_dropped(server):
    _Fake.answer = {"title": "가상 시설 종합계획 수정 보완 추진 상황보고", "date": "2023-10-15", "confidence": "high"}
    p = _ex(server).propose(None, ["가 상 시 설 종 합 계 획 수 정 보 완 추 진 상 황 보 고 | QX ol\n가상 본문\n"])
    assert p.title and p.doc_date is None


def test_garbage_response_falls_back(server):
    _Fake.answer = "not json"
    p = _ex(server).propose(None, [PAGE])
    assert LLM_REASON not in p.review_reasons


def test_unreachable_server_falls_back(capsys):
    ex = OllamaTitleExtractor(url="http://127.0.0.1:9", model="fake", timeout_s=2)
    p = ex.propose(None, [PAGE])
    ex.propose(None, [PAGE])
    assert LLM_REASON not in p.review_reasons
    assert capsys.readouterr().err.count("로컬 LLM 호출 실패") == 1


def test_bad_url_rejected():
    with pytest.raises(ValueError):
        OllamaTitleExtractor(url="file:///etc/passwd")


def test_guards():
    assert not title_supported("2026-03-05", "2026-03-05 가상")
    assert not title_supported("가" * 151, "가" * 200)
    assert title_supported("Quarterly Facilities Summary", "Quarterly  Facilities Summary\nbody")
    assert date_supported("2026-03-05", "작성일 2026. 3. 5.") == "2026-03-05"
    assert date_supported("2026-03-05", "26.03.05 작성") == "2026-03-05"
    assert date_supported("2026-03-05", "2026. 3. 15.") is None
    assert date_supported("bad", "2026. 3. 5.") is None
    assert date_supported("2026-02-30", "작성일 2026. 2. 30.") is None


def test_llm_title_with_range_marks_is_filename_safe():
    name = sanitize_component("제3차 계획(22~31년)/보완: 상황?")
    assert "/" not in name and ":" not in name and "?" not in name


def test_cli_engine_selection(monkeypatch):
    p = cli.build_parser()
    args = p.parse_args(["status"])
    monkeypatch.delenv("SCANINBOX_TITLE_ENGINE", raising=False)
    assert isinstance(cli._create_title_extractor(args), RuleTitleExtractor)
    args = p.parse_args(["--title-engine", "ollama", "--ollama-url", "http://127.0.0.1:1", "status"])
    ex = cli._create_title_extractor(args)
    assert isinstance(ex, OllamaTitleExtractor) and ex.url == "http://127.0.0.1:1"
    monkeypatch.setenv("SCANINBOX_TITLE_ENGINE", "bogus")
    with pytest.raises(ValueError):
        cli._create_title_extractor(p.parse_args(["status"]))


def test_confident_rule_title_skips_llm(server):
    _Fake.answer = {"title": "다른 제목", "date": None, "confidence": "high"}
    p = _ex(server).propose(None, ["가상 시설 운영 계획\n2026. 3. 5.\n1. 배경: 가상.\n"])
    assert p.title == "가상 시설 운영 계획" and not _Fake.requests


@pytest.mark.parametrize("raw", ["[]", '{"response": {"title": "x"}}', '{"other": 1}'])
def test_unexpected_envelope_falls_back(raw, monkeypatch):
    import io
    import urllib.request as ur

    class _R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(ur, "urlopen", lambda *a, **k: _R(raw.encode()))
    p = OllamaTitleExtractor(url="http://127.0.0.1:1", model="fake").propose(None, [PAGE])
    assert LLM_REASON not in p.review_reasons


# ---- 이미지 모드 -------------------------------------------------------------------------------

def _pdf(tmp_path, text="가상 문서"):
    from reportlab.pdfgen import canvas
    p = tmp_path / "v.pdf"
    c = canvas.Canvas(str(p))
    c.drawString(72, 720, text)
    c.save()
    return p


def _vx(url):
    return OllamaTitleExtractor(url=url, model="fake-vl", timeout_s=5, vision=True)


def test_vision_title_used_when_ocr_garbled(server, tmp_path):
    pytest.importorskip("pypdfium2")
    _Fake.answer = {"title": "가상 시설 종합계획 수정계획", "date": "2026-03-05", "confidence": "high"}
    p = _vx(server).propose(_pdf(tmp_path), ["7l 상 Al 셜 | QX ol\n"])
    assert p.title == "가상 시설 종합계획 수정계획" and p.doc_date == "2026-03-05"
    assert VISION_REASON in p.review_reasons
    req = _Fake.requests[0]
    assert req["model"] == "fake-vl" and len(req["images"]) == 1 and "이미지" in req["prompt"]


def test_vision_agreeing_with_confident_rule_keeps_rule(server, tmp_path):
    pytest.importorskip("pypdfium2")
    _Fake.answer = {"title": "가상 시설 운영계획", "date": None, "confidence": "high"}
    p = _vx(server).propose(_pdf(tmp_path), ["가상 시설 운영 계획\n2026. 3. 5.\n1. 배경: 가상.\n"])
    assert p.title == "가상 시설 운영 계획" and not p.review_reasons


def test_vision_overrides_confident_but_different_rule(server, tmp_path):
    pytest.importorskip("pypdfium2")
    _Fake.answer = {"title": "가상 학생 검사 결과 안내문", "date": None, "confidence": "high"}
    p = _vx(server).propose(_pdf(tmp_path), ["가상시 가상구 가상로 123\n본문\n"])
    assert p.title == "가상 학생 검사 결과 안내문" and VISION_REASON in p.review_reasons


def test_vision_low_confidence_falls_back_to_text_path(server, tmp_path):
    pytest.importorskip("pypdfium2")
    _Fake.answer = {"title": "아무거나", "date": None, "confidence": "low"}
    p = _vx(server).propose(_pdf(tmp_path), [PAGE])
    assert VISION_REASON not in p.review_reasons
    assert len(_Fake.requests) == 2 and "images" not in _Fake.requests[1]


def test_vision_without_pdf_uses_text_path(server):
    _Fake.answer = {"title": "가상 시설 종합계획 수정 보완 추진 상황보고", "date": None, "confidence": "high"}
    p = _vx(server).propose(None, [PAGE])
    assert LLM_REASON in p.review_reasons and "images" not in _Fake.requests[0]


def test_vision_guards():
    assert same_title("제107회 전국체전 설문조사", "제 107 회 전국체전 설문 조사")
    assert same_title("가상 성장평가 기록지", "「가상 성장평가기록지」")
    assert not same_title("경기도 고양시 가상로 1", "가상 학생 검사 결과 안내문")
    assert not same_title("가상 시설 운영계획", "2026년도 가상 시설 안전관리 운영계획")  # 일부만 같음
    assert not same_title("2025년 가상 계획", "2026년 가상 계획")
    assert date_valid("2026-02-30") is None and date_valid("1999-01-01") is None and date_valid("2026-03-05")
    assert not title_plausible("2026.") and title_plausible("가상 계획")


def test_cli_vision_engine_default_model(monkeypatch):
    monkeypatch.delenv("SCANINBOX_OLLAMA_MODEL", raising=False)
    p = cli.build_parser()
    ex = cli._create_title_extractor(p.parse_args(["--title-engine", "ollama-vision", "status"]))
    assert ex.vision and ex.model == "qwen3.8:27b"
    ex = cli._create_title_extractor(p.parse_args(["--title-engine", "ollama", "status"]))
    assert not ex.vision and ex.model == "qwen3:30b-a3b"
