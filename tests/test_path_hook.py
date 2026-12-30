"""파일 경로 조회 훅(hooks/path_kb.py): 세션이 만진 파일을 근거로 둔 Q&A 의 번호와 질문을 넣는다."""
import io
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

from hooks import path_kb
from kb import uselog
from kb.db import connect
from kb.store import Store
from tests.test_hook import FakeRemote, _cred_file

ROOT = Path(__file__).resolve().parent.parent
FILE = r"D:\proj\src\routes\index.js"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """세션 상태 파일(<home>/.fast-question/stop/<session_id>.paths)을 임시 폴더에 둔다."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return tmp_path / "home"


def _item(i, q="질문", state="trusted"):
    return {"id": i, "category_path": "이관 > NAS", "question": q, "answer": "넣지 않는 답변", "evidence_state": state}


class Fake:
    """검색어 → 맞는 항목. 받은 검색어를 순서대로 남긴다."""

    def __init__(self, table: dict):
        self.table, self.seen = table, []

    def __call__(self, query, timeout):
        self.seen.append(query)
        assert 0 < timeout <= path_kb.BUDGET_S
        got = self.table.get(query, [])
        if isinstance(got, Exception):
            raise got
        return {"hits": got, "similar": [_item(99, "비슷한 항목")]}


def touch(find, file_path=FILE, session="s-1", tool="Read", **kw):
    return path_kb.run({"session_id": session, "cwd": r"D:\proj", "tool_name": tool,
                        "tool_input": {"file_path": file_path}}, find=find, **kw)


def test_hit_with_three_segments_lists_id_and_question_only():
    find = Fake({'path:"src/routes/index.js"': [_item(3, "lea 라우트 등록 순서는?"), _item(4, "index.js 가 읽는 설정은?")]})
    text = touch(find)
    assert text.splitlines() == ["[fast-question] 이 파일을 근거로 둔 Q&A 2건 (본문은 kb_get <id>)",
                                 "- #3 lea 라우트 등록 순서는?", "- #4 index.js 가 읽는 설정은?"]
    assert find.seen == ['path:"src/routes/index.js"']  # 맞았으면 두 단계로 다시 찾지 않는다
    assert "넣지 않는 답변" not in text and "#99" not in text  # 답변과 비슷한 항목은 넣지 않는다
    assert [(r["kind"], r["items"]) for r in uselog.read()] == [
        ("path_hit", [[3, "lea 라우트 등록 순서는?"], [4, "index.js 가 읽는 설정은?"]])]


def test_falls_back_to_two_segments_but_never_to_the_file_name():
    find = Fake({'path:"routes/index.js"': [_item(5, "두 단계로 찾은 질문")], 'path:"index.js"': [_item(6)],
                 "path:index.js": [_item(6)]})
    assert "#5 두 단계로 찾은 질문" in touch(find)
    assert find.seen == ['path:"src/routes/index.js"', 'path:"routes/index.js"']
    none = Fake({'path:"index.js"': [_item(6)], "path:index.js": [_item(6)]})
    assert touch(none, session="s-2") == ""
    assert none.seen == ['path:"src/routes/index.js"', 'path:"routes/index.js"']
    root = Fake({})  # 드라이브 바로 아래 파일은 파일 이름만으로 찾게 되므로 찾지 않는다
    assert touch(root, r"D:\index.js", session="s-3") == "" and root.seen == []
    two = Fake({})
    touch(two, r"D:\routes\index.js", session="s-4")
    assert two.seen == ['path:"routes/index.js"']


@pytest.mark.parametrize("file_path, queries", [
    (r"D:\proj\src\routes\index.js", ['path:"src/routes/index.js"', 'path:"routes/index.js"']),
    ("D:/proj/src/routes/index.js", ['path:"src/routes/index.js"', 'path:"routes/index.js"']),
    (r"D:\0. dle\be api\Main App.java", ['path:"0. dle/be api/Main App.java"', 'path:"be api/Main App.java"']),
    ("/home/me/proj/kb/store.py", ['path:"proj/kb/store.py"', 'path:"kb/store.py"']),
])
def test_queries_use_forward_slashes(file_path, queries):
    assert path_kb.queries(file_path) == queries


def test_second_touch_of_the_same_file_and_repeated_items_are_silent(home):
    find = Fake({'path:"src/routes/index.js"': [_item(3, "첫 질문")],
                 'path:"src/routes/other.js"': [_item(3, "첫 질문"), _item(7, "다른 질문")]})
    assert "#3" in touch(find)
    assert touch(find, tool="Edit") == "" and touch(find, FILE.replace("\\", "/").upper()) == ""
    assert len(find.seen) == 1  # 같은 파일은 다시 찾지 않는다(구분자·대소문자가 달라도)
    text = touch(find, r"D:\proj\src\routes\other.js")
    assert "#7 다른 질문" in text and "#3" not in text and "Q&A 1건" in text  # 이미 넣은 항목은 다시 넣지 않는다
    assert "#3" in touch(find, session="s-other")  # 세션마다 따로 센다
    state = json.loads((home / ".fast-question" / "stop" / "s-1.paths").read_text(encoding="utf-8"))
    assert state["ids"] == [3, 7] and len(state["paths"]) == 2


@pytest.mark.parametrize("file_path", [
    r"C:\Users\me\.claude\skills\qa\SKILL.md",
    r"D:\proj\node_modules\express\lib\router\index.js",
    r"D:\proj\.git\hooks\pre-commit.sample",
    r"D:\proj\.venv\Lib\site-packages\x\y.py",
    r"C:\Users\me\AppData\Local\Temp\claude\s\1\note.md",
    "/tmp/work/a.py",
    r"D:\proj\src\Makefile",
    r"D:\proj\src\.gitignore",
    "",
])
def test_skipped_paths_are_not_looked_up(file_path):
    find = Fake({})
    assert touch(find, file_path) == "" and find.seen == []


def test_paths_under_the_system_temp_folder_are_skipped(tmp_path):
    find = Fake({})
    assert touch(find, str(tmp_path / "proj" / "src" / "a.py")) == "" and find.seen == []


def test_missing_session_or_file_path_is_silent():
    find = Fake({'path:"src/routes/index.js"': [_item(3)]})
    assert touch(find, session="") == ""
    assert path_kb.run({"session_id": "s-1", "tool_input": {}}, find=find) == ""
    assert path_kb.run({"session_id": "s-1", "tool_input": None}, find=find) == ""
    assert path_kb.run({"session_id": "s-1", "tool_input": {"file_path": 3}}, find=find) == ""
    assert find.seen == []


def test_stale_marker_and_limits():
    long = "가" * 300
    items = [_item(i, long if i % 2 else f"질문 {i}", "stale" if i == 2 else "trusted") for i in range(1, 9)]
    text = touch(Fake({'path:"src/routes/index.js"': items}))
    lines = text.splitlines()
    assert lines[0] == "[fast-question] 이 파일을 근거로 둔 Q&A 5건 (본문은 kb_get <id>)"
    assert lines[2] == "- #2 질문 2 (stale)" and "(stale)" not in lines[1]
    assert [ln.split()[1] for ln in lines[1:6]] == ["#1", "#2", "#3", "#4", "#5"] and lines[6] == "- 외 3건"
    assert len(text) < path_kb.MAX_TEXT and lines[1].endswith("…")
    worst = path_kb.text_of([_item(100000 + i, long, "stale") for i in range(5)], more=15)
    assert len(worst) <= path_kb.MAX_TEXT and worst.count("(stale)") >= 4


def test_lookup_error_is_silent_and_pauses_lookups(home):
    find = Fake({'path:"src/routes/index.js"': OSError("down"), 'path:"src/routes/other.js"': [_item(8)]})
    assert touch(find, now=lambda: 1000.0) == ""
    assert touch(find, r"D:\proj\src\routes\other.js", now=lambda: 1000.0 + path_kb.PAUSE_S - 1) == ""
    assert find.seen == ['path:"src/routes/index.js"']  # 쉬는 동안에는 서버를 부르지 않는다
    assert "#8" in touch(find, r"D:\proj\src\routes\other.js", now=lambda: 1000.0 + path_kb.PAUSE_S + 1)
    find.table['path:"src/routes/index.js"'] = [_item(3)]
    assert "#3" in touch(find, now=lambda: 2000.0)  # 실패한 파일은 찾은 것으로 적지 않았다
    assert uselog.read()[0]["kind"] == "path_hit"


def test_malformed_result_and_broken_state_file_are_silent(home):
    assert touch(lambda q, t: {"hits": "x"}) == ""
    assert touch(lambda q, t: {"hits": [{"question": "번호 없음"}, "글자"]}, session="s-2") == ""
    assert touch(lambda q, t: [], session="s-3") == ""  # 사전이 아니면 조회 실패로 본다
    state = home / ".fast-question" / "stop" / "s-4.paths"
    state.write_text("{broken", encoding="utf-8")
    assert "#3" in touch(Fake({'path:"src/routes/index.js"': [_item(3)]}), session="s-4")


def test_lookup_is_not_started_when_the_time_budget_is_spent():
    find = Fake({'path:"routes/index.js"': [_item(5)]})
    ticks = iter([1.9, 1.9])
    assert touch(find, clock=lambda: next(ticks), started=0.0) == "" and find.seen == []
    assert "#5" in touch(find)  # 시간이 없어 찾지 못한 파일은 다음에 다시 찾는다


def _db_with_evidence(tmp_path):
    """같은 이름의 파일 둘(routes/index.js, lib/index.js)을 각각 근거로 둔 항목 둘."""
    src = tmp_path / "work" / "proj" / "src" / "routes"
    src.mkdir(parents=True)
    for name in ("index.js", "user.js"):
        (src / name).write_text("const a = 1\n", encoding="utf-8")
    other = tmp_path / "work" / "other" / "lib"
    other.mkdir(parents=True)
    (other / "index.js").write_text("const b = 2\n", encoding="utf-8")
    db = tmp_path / "kb.sqlite3"
    s = Store(connect(db), "claude")
    s.add_category("이관")
    one = s.add_qa("이관", "lea 라우트 등록 순서는 어디서 정해지나", "index.js 가 위에서부터 등록한다.",
                   evidence=[{"kind": "file", "path": str(src / "index.js")}])["item"]["id"]
    s.add_qa("이관", "other 모듈의 진입 파일이 읽는 값", "b 를 읽는다.",
             evidence=[{"kind": "file", "path": str(other / "index.js")}])
    s.conn.close()
    return db, src, one


def test_hook_reads_the_local_db_by_evidence_path(tmp_path, monkeypatch, capsysbinary):
    """실제 검색(로컬 DB)으로 확인한다. 근거 파일이 pytest 임시 폴더에 있어 임시 폴더 제외 규칙만 끈다."""
    db, src, one = _db_with_evidence(tmp_path)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"db_path": str(db), "port": 1}), encoding="utf-8")
    monkeypatch.setenv("FAST_QUESTION_CONFIG", str(cfg))
    monkeypatch.setattr(path_kb, "SKIP_DIRS", path_kb.SKIP_DIRS - {"temp", "tmp"})
    monkeypatch.setattr(path_kb.tempfile, "gettempdir", lambda: str(tmp_path / "none"))

    def hook(name, bom=b""):
        data = bom + json.dumps({"session_id": "s-1", "cwd": str(src), "tool_name": "Read",
                                 "tool_input": {"file_path": str(src / name)}}).encode("utf-8")
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
        assert path_kb.main() == 0
        return capsysbinary.readouterr().out
    out = hook("index.js", bom=b"\xef\xbb\xbf")  # 윈도우 도구가 붙인 BOM 을 떼고 읽는다
    assert out.isascii()
    got = json.loads(out)["hookSpecificOutput"]
    # 같은 이름의 다른 파일(other/lib/index.js)을 근거로 둔 항목은 넣지 않는다
    assert got["hookEventName"] == "PostToolUse" and got["additionalContext"].splitlines() == [
        "[fast-question] 이 파일을 근거로 둔 Q&A 1건 (본문은 kb_get <id>)", f"- #{one} lea 라우트 등록 순서는 어디서 정해지나"]
    assert hook("index.js") == b""
    assert hook("user.js") == b""  # 근거로 둔 항목이 없는 파일


def _process(tmp_path, stdin: bytes, cred: Path | None = None, db: Path | None = None):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"db_path": str(db or tmp_path / "none.sqlite3"), "port": 1}), encoding="utf-8")
    return subprocess.run([sys.executable, str(ROOT / "hooks" / "path_kb.py")], input=stdin, capture_output=True,
                          timeout=60, env={"FAST_QUESTION_CONFIG": str(path), "SYSTEMROOT": r"C:\Windows",
                                           "USERPROFILE": str(tmp_path / "home"),
                                           "FQ_CREDENTIALS": str(cred or tmp_path / "none.json"),
                                           "FQ_USELOG": str(tmp_path / "use.jsonl")})


def _stdin(file_path=FILE, session="s-1") -> bytes:
    return json.dumps({"session_id": session, "cwd": r"D:\proj", "tool_name": "Edit",
                       "tool_input": {"file_path": file_path}}).encode("utf-8")


def test_hook_process_asks_the_remote_server_with_the_token(tmp_path):
    remote = FakeRemote(hits=[_item(7, "원격에 있는 라우트 질문", "stale")])
    try:
        cred = _cred_file(tmp_path, remote.url)
        r = _process(tmp_path, _stdin(), cred)
        again = _process(tmp_path, _stdin(), cred)
    finally:
        remote.close()
    assert r.returncode == 0 and r.stdout.isascii()
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    assert out["additionalContext"].splitlines()[1] == "- #7 원격에 있는 라우트 질문 (stale)"
    assert again.returncode == 0 and again.stdout == b""
    assert [(unquote(path), auth) for path, auth in remote.seen] == [
        ('/api/search?q=path:"src/routes/index.js"&limit=20', "Bearer fq_pat_test")]


@pytest.mark.parametrize("stdin", [b"not json", b"", b"[1, 2]", b'{"session_id": "s-1"}', b"\xff\xfe{",
                                   b'{"session_id": "s-1", "tool_input": "x"}'])
def test_hook_process_exits_zero_on_malformed_stdin(tmp_path, stdin):
    r = _process(tmp_path, stdin)
    assert r.returncode == 0 and r.stdout == b""


def test_hook_process_is_silent_when_the_remote_server_is_down(tmp_path):
    cred = _cred_file(tmp_path, "http://127.0.0.1:1")
    r = _process(tmp_path, _stdin(), cred)
    assert r.returncode == 0 and r.stdout == b""
    state = tmp_path / "home" / ".fast-question" / "stop" / "s-1.paths"
    if state.exists():  # 연결 거부가 제한 시간보다 늦게 오는 PC 에서는 상태를 쓰기 전에 끝난다
        assert json.loads(state.read_text(encoding="utf-8"))["paths"] == []


def test_hook_process_reads_the_local_db_within_the_budget_when_web_is_down(tmp_path):
    """로컬 web 이 꺼져 있어도 제한 시간 안에 DB 를 읽어 답한다. 근거는 임시 폴더 밖에 있어야 해서 저장소의 파일을 쓴다."""
    target = ROOT / "hooks" / "path_kb.py"
    db = tmp_path / "kb.sqlite3"
    s = Store(connect(db), "claude")
    s.add_category("fast-question")
    one = s.add_qa("fast-question", "파일 경로 조회 훅이 파일 이름만으로 찾지 않는 이유", "같은 이름의 무관한 파일이 섞인다.",
                   evidence=[{"kind": "file", "path": str(target)}])["item"]["id"]
    s.conn.close()
    r = _process(tmp_path, _stdin(str(target)), db=db)
    assert r.returncode == 0
    assert json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"].splitlines()[1].startswith(f"- #{one} ")
