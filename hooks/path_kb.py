"""Claude Code PostToolUse 훅(Read·Edit·Write·MultiEdit). 세션이 파일을 읽거나 고치면 그 파일을 근거로 둔 Q&A 의 번호와 질문을 넣는다.

즉석 질문 훅(hooks/ask_kb.py)은 짧은 질문 꼴의 입력에만 발동하고, kb_search 는 모델이 스스로 불러야 한다. 작업 지시로
시작한 세션은 둘 다 거치지 않고 파일부터 연다. 이 훅은 만지는 파일의 경로로 찾으므로 입력의 꼴과 모델의 판단에 기대지 않는다.

- 검색어는 경로의 끝 세 단계(`path:"routes/api/index.js"`), 0건이면 끝 두 단계다. 파일 이름만으로는 찾지 않는다
  (`index.js` 는 무관한 파일의 항목과 섞인다). 서버의 path: 는 근거 경로에 그 글자가 들어 있는지를 보므로(kb/search.py
  _path_ids) 맨 앞 단계가 다른 폴더 이름의 뒷부분과 같거나(`b/x.js` 와 `lib/x.js`) 확장자가 앞부분만 같은(`a.js` 와
  `a.json`) 파일의 항목이 섞일 수 있다. 검색 결과에 근거 경로가 실려 오지 않아 여기서 다시 거르지 못한다.
- 조회 경로와 설정은 즉석 질문 훅과 같다(ask_kb.source: 원격 자격 증명, 없으면 로컬 web, 꺼져 있으면 로컬 DB).
- 세션마다 파일 하나는 한 번만 찾고 항목 하나는 한 번만 넣는다. 기록은 세션 상태 폴더의 <session_id>.paths 다
  (ask_kb.session_file). session_id 가 없으면 한 번만 넣는 것을 지킬 수 없어 아무것도 하지 않는다.
- 조회가 실패하면 PAUSE_S 동안 이 세션에서 찾지 않는다. 서버가 꺼져 있을 때 파일을 열 때마다 제한 시간만큼 기다리지 않게 한다.
  실패한 파일은 찾은 것으로 적지 않으므로 그 뒤에 다시 만지면 찾는다.
- .claude·node_modules·.git·.venv·임시 폴더 아래의 파일과 확장자가 없는 파일은 찾지 않는다.
- 넣는 글은 번호와 질문뿐이다(MAX_ITEMS 건, MAX_TEXT 자 이하). 답변은 모델이 kb_get 으로 읽는다.
- 어떤 실패든 아무것도 출력하지 않고 0 으로 끝난다. 직접 실행할 때는 시작 뒤 BUDGET_S 가 지나면 프로세스를 0 으로 끝낸다.

등록: scripts/install.py 와 플러그인은 이 훅을 등록하지 않는다. ~/.claude/settings.json 의 hooks.PostToolUse 에
matcher "Read|Edit|Write|MultiEdit" 로 직접 넣는다.
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hooks import ask_kb  # noqa: E402

BUDGET_S = 2.0  # 시작부터 끝까지의 제한 시간. 도구 결과가 이 훅을 기다리는 동안 모델이 멈춘다
MIN_CALL_S = 0.3  # 남은 시간이 이보다 짧으면 조회를 시작하지 않는다
MARGIN_S = 0.2  # 조회 뒤 상태 파일을 쓰고 출력하는 데 남겨 두는 시간
LOCAL_WEB_S = 0.4  # 로컬 web 서버 응답을 기다리는 시간. 떠 있으면 수 ms 에 답한다
PAUSE_S = 300  # 조회가 실패한 뒤 이 세션에서 찾지 않는 시간
MAX_ITEMS = 5
MAX_TEXT = 700
MAX_QUESTION = 110  # 질문 한 줄의 글자 수. 질문은 가중 길이 300 까지라 다섯 줄이 MAX_TEXT 를 넘을 수 있다
LIMIT = 20  # 서버에 청하는 건수. 이 세션에 이미 넣은 항목을 뺀 뒤 MAX_ITEMS 건을 채우려고 넉넉히 받는다
SKIP_DIRS = {".claude", "node_modules", ".git", ".venv", "temp", "tmp"}
SEEN = ".paths"  # 이 세션에서 찾은 파일 경로와 넣은 항목 번호


def parts_of(file_path: str) -> list[str]:
    """경로를 / 로 나눈 단계. 드라이브(`d:`)는 뺀다."""
    parts = [p for p in file_path.replace("\\", "/").split("/") if p]
    return parts[1:] if parts and parts[0].endswith(":") else parts


def skipped(file_path: str) -> bool:
    parts = parts_of(file_path)
    if len(parts) < 2 or not PurePosixPath(parts[-1]).suffix or '"' in file_path:
        return True  # 한 단계뿐이면 파일 이름만으로 찾게 된다. 따옴표는 검색어의 구절 문법을 깬다
    if any(p.lower() in SKIP_DIRS for p in parts[:-1]):
        return True
    try:
        temp = tempfile.gettempdir().replace("\\", "/").rstrip("/").lower()
    except OSError:
        return False
    return key_of(file_path).startswith(temp + "/")


def key_of(file_path: str) -> str:
    return file_path.replace("\\", "/").rstrip("/").lower()


def queries(file_path: str) -> list[str]:
    """끝 세 단계, 끝 두 단계의 순서로 만든 검색어. 단계에 공백이 있을 수 있어 구절로 감싼다."""
    parts = parts_of(file_path)
    return [f'path:"{"/".join(parts[-n:])}"' for n in (3, 2) if len(parts) >= n]


def text_of(items: list[dict], more: int = 0) -> str:
    lines = []
    for h in items:
        q = " ".join(str(h.get("question", "")).split())
        if len(q) > MAX_QUESTION:
            q = q[:MAX_QUESTION - 1] + "…"
        lines.append(f"- #{h['id']} {q}" + (" (stale)" if h.get("evidence_state") == "stale" else ""))
    if more:
        lines.append(f"- 외 {more}건")
    head = f"[fast-question] 이 파일을 근거로 둔 Q&A {len(items)}건 (본문은 kb_get <id>)"
    while lines and len("\n".join([head, *lines])) > MAX_TEXT:
        lines.pop()  # 줄 중간에서 자르지 않는다
    return "\n".join([head, *lines])


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    return {"paths": [p for p in state.get("paths", []) if isinstance(p, str)] if isinstance(state.get("paths"), list) else [],
            "ids": [i for i in state.get("ids", []) if isinstance(i, int)] if isinstance(state.get("ids"), list) else [],
            "paused_until": state.get("paused_until") if isinstance(state.get("paused_until"), (int, float)) else 0}


def save_state(path: Path, state: dict) -> None:
    """임시 파일에 쓴 뒤 바꿔 끼운다. 한 응답의 도구 호출 여러 개가 이 훅을 동시에 띄워도 반쯤 쓰인 파일을 읽지 않게 한다."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def finder(src: tuple):
    """ask_kb.source() 가 정한 곳에서 찾는 (검색어, 제한 시간) → 검색 결과 함수.
    로컬에서는 web 서버에 LOCAL_WEB_S 만 기다리고, 한 번 실패하면 그 뒤 검색어는 DB 를 바로 읽는다. 윈도우에서 닫힌
    포트로의 연결은 거부가 아니라 제한 시간까지 기다리다 끝나므로(이 PC 실측 1.8초 제한에 1.87초), ask_kb.lookup 처럼
    검색어마다 web 을 먼저 부르면 DB 를 읽기 전에 BUDGET_S 가 지난다."""
    cred, cfg = src
    if cred:
        return lambda query, timeout: ask_kb.remote_lookup(query, cred, LIMIT, timeout)
    web_down = False

    def local(query: str, timeout: float) -> dict:
        nonlocal web_down
        if not web_down:
            try:
                return ask_kb._from_web(query, cfg, LIMIT, min(timeout, LOCAL_WEB_S))
            except Exception:  # noqa: BLE001 - web 이 꺼져 있거나 응답이 이상하면 DB 를 직접 읽는다
                web_down = True
        return ask_kb._from_db(query, cfg, LIMIT)
    return local


def run(data: dict, find=None, clock=time.monotonic, now=time.time, started: float | None = None) -> str:
    """넣을 글. 넣을 것이 없으면 빈 문자열. find 는 (검색어, 제한 시간) → 검색 결과다(테스트가 바꿔 끼운다)."""
    started = clock() if started is None else started
    session_id = str(data.get("session_id") or "")
    file_path = (data.get("tool_input") or {}).get("file_path")
    if not session_id or not isinstance(file_path, str) or not file_path.strip() or skipped(file_path):
        return ""
    state_file = ask_kb.session_file(session_id, SEEN)
    state = load_state(state_file)
    key = key_of(file_path)
    if key in state["paths"] or now() < state["paused_until"]:
        return ""
    if find is None:
        src = ask_kb.source()
        if src is None:
            return ""
        find = finder(src)
    hits: list[dict] = []
    try:
        for query in queries(file_path):
            left = BUDGET_S - MARGIN_S - (clock() - started)
            if left < MIN_CALL_S:
                return ""  # 찾지 못한 채 끝난 파일은 적지 않는다. 다음에 만질 때 다시 찾는다
            hits = [h for h in find(query, left).get("hits", []) if isinstance(h, dict) and isinstance(h.get("id"), int)]
            if hits:
                break
    except Exception:  # noqa: BLE001 - 서버가 꺼져 있거나 응답이 이상하다
        state["paused_until"] = now() + PAUSE_S
        save_state(state_file, state)
        return ""
    fresh = [h for h in hits if h["id"] not in state["ids"]]
    shown = fresh[:MAX_ITEMS]
    state["paths"].append(key)
    state["ids"] += [h["id"] for h in shown]
    state["paused_until"] = 0
    save_state(state_file, state)
    if not shown:
        return ""
    from kb import uselog
    uselog.record("path_hit", [(h["id"], h.get("question", "")) for h in shown], str(data.get("cwd", "")))
    return text_of(shown, len(fresh) - len(shown))


def main(before_write=None, started: float | None = None) -> int:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(raw) if raw.strip() else {}
        text = run(data, started=started) if isinstance(data, dict) else ""
        if not text:
            return 0
        out = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        if before_write:
            before_write()
        sys.stdout.write(json.dumps(out))  # ensure_ascii 기본값: 출력이 ASCII 라 콘솔 인코딩과 무관하다
    except Exception:  # noqa: BLE001 - 훅 실패가 도구 결과를 막지 않게 한다
        return 0
    return 0


if __name__ == "__main__":
    # 조회의 제한 시간은 소켓 단계마다 따로 걸려 합이 BUDGET_S 를 넘을 수 있다. 넘으면 출력 없이 끝낸다.
    # 출력을 시작하기 전에 타이머를 꺼서 JSON 이 중간에 끊기지 않게 한다
    begun = time.monotonic()
    watchdog = threading.Timer(BUDGET_S, lambda: os._exit(0))
    watchdog.daemon = True
    watchdog.start()
    code = main(before_write=watchdog.cancel, started=begun)
    sys.stdout.flush()
    os._exit(code)  # 타이머 스레드와 열린 소켓의 정리를 기다리지 않는다
