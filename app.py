# ============================================================
# 방핑 애너그램 게임 서버
# - SQLite 문제은행
# - 진행자/관객 화면 상태 공유
# - 팀별 정답 체크 및 최종 순위 집계
# - 포스터 이미지는 static/posters 폴더에서 제공
# ============================================================

from __future__ import annotations

import json
import mimetypes
import os
import re
import sqlite3
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "anagram.db"
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000"))
TEAM_COUNT = 5

DB_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()

STATE = {
    "problem_id": None,
    "phase": "idle",  # idle | ready | running | reveal | results
    "started_at": None,
    # GM에서 선택한 진행 제한시간. 문제 DB 값은 건드리지 않고 게임 상태에서만 덮어쓴다.
    "selected_limit_seconds": 30,
    "revision": 0,
}

CHO = ["ㄱ","ㄲ","ㄴ","ㄷ","ㄸ","ㄹ","ㅁ","ㅂ","ㅃ","ㅅ","ㅆ","ㅇ","ㅈ","ㅉ","ㅊ","ㅋ","ㅌ","ㅍ","ㅎ"]
JUNG = ["ㅏ","ㅐ","ㅑ","ㅒ","ㅓ","ㅔ","ㅕ","ㅖ","ㅗ","ㅘ","ㅙ","ㅚ","ㅛ","ㅜ","ㅝ","ㅞ","ㅟ","ㅠ","ㅡ","ㅢ","ㅣ"]
JONG = ["","ㄱ","ㄲ","ㄳ","ㄴ","ㄵ","ㄶ","ㄷ","ㄹ","ㄺ","ㄻ","ㄼ","ㄽ","ㄾ","ㄿ","ㅀ","ㅁ","ㅂ","ㅄ","ㅅ","ㅆ","ㅇ","ㅈ","ㅊ","ㅋ","ㅌ","ㅍ","ㅎ"]


def db_connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with DB_LOCK, db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS problems (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                answer TEXT NOT NULL,
                shop_name TEXT NOT NULL DEFAULT '',
                play_time TEXT NOT NULL DEFAULT '',
                official_difficulty TEXT NOT NULL DEFAULT '',
                limit_seconds INTEGER NOT NULL DEFAULT 30,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(problems)").fetchall()}
        if "genre" not in cols:
            conn.execute("ALTER TABLE problems ADD COLUMN genre TEXT NOT NULL DEFAULT ''")
        if "poster_filename" not in cols:
            conn.execute("ALTER TABLE problems ADD COLUMN poster_filename TEXT NOT NULL DEFAULT ''")
        # 문제 출제 순서: 기존 DB에는 자동으로 컬럼을 추가하고 현재 순서를 보존한다.
        if "sort_order" not in cols:
            conn.execute("ALTER TABLE problems ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
            rows = conn.execute("SELECT id FROM problems ORDER BY id ASC").fetchall()
            for idx, row in enumerate(rows, start=1):
                conn.execute("UPDATE problems SET sort_order=? WHERE id=?", (idx, row["id"]))

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS team_results (
                problem_id INTEGER NOT NULL,
                team_no INTEGER NOT NULL,
                correct INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (problem_id, team_no),
                FOREIGN KEY (problem_id) REFERENCES problems(id) ON DELETE CASCADE
            )
            """
        )
        count = conn.execute("SELECT COUNT(*) AS c FROM problems").fetchone()["c"]
        if count == 0:
            conn.execute(
                """
                INSERT INTO problems
                (source, answer, shop_name, play_time, official_difficulty, limit_seconds)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("앵훈남술망", "행운만물상", "", "", "", 30),
            )
        conn.commit()


def clean_for_jamo(text: str) -> str:
    # Spaces and common separators are presentation only, not anagram inventory.
    return re.sub(r"[\s·:|/\\\-_,.()\[\]{}]+", "", text or "")


def split_jamo(text: str) -> list[str]:
    out: list[str] = []
    for ch in clean_for_jamo(text):
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            n = code - 0xAC00
            cho = n // 588
            jung = (n % 588) // 28
            jong = n % 28
            out.append(CHO[cho])
            out.append(JUNG[jung])
            if JONG[jong]:
                out.append(JONG[jong])
        else:
            out.append(ch)
    return out


# 애너그램과 정답을 자모 단위로 분해해 부족/초과 자모를 계산한다.
def inventory_diff(source: str, answer: str):
    from collections import Counter

    a = Counter(split_jamo(source))
    b = Counter(split_jamo(answer))
    missing = []
    extra = []
    for k in sorted(set(a) | set(b)):
        if a[k] < b[k]:
            missing.append({"jamo": k, "count": b[k] - a[k]})
        elif a[k] > b[k]:
            extra.append({"jamo": k, "count": a[k] - b[k]})
    return {"ok": not missing and not extra, "missing": missing, "extra": extra}


def row_to_problem(row):
    return {
        "id": row["id"],
        "source": row["source"],
        "answer": row["answer"],
        "shop_name": row["shop_name"],
        "play_time": row["play_time"],
        "official_difficulty": row["official_difficulty"],
        "genre": row["genre"] if "genre" in row.keys() else "",
        "poster_filename": row["poster_filename"] if "poster_filename" in row.keys() else "",
        "sort_order": row["sort_order"] if "sort_order" in row.keys() else row["id"],
        "limit_seconds": row["limit_seconds"],
    }


def get_problem(problem_id):
    if problem_id is None:
        return None
    with DB_LOCK, db_connect() as conn:
        row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    return row_to_problem(row) if row else None


def get_all_problems():
    with DB_LOCK, db_connect() as conn:
        rows = conn.execute("SELECT * FROM problems ORDER BY sort_order ASC, id ASC").fetchall()
    return [row_to_problem(r) for r in rows]



# 문제별 팀 체크 기록을 합산해 1~5팀 누적 순위를 계산한다.
def get_results():
    problems = get_all_problems()
    with DB_LOCK, db_connect() as conn:
        rows = conn.execute(
            "SELECT problem_id, team_no, correct FROM team_results WHERE correct = 1"
        ).fetchall()

    by_problem = {str(p["id"]): [] for p in problems}
    totals = {team_no: 0 for team_no in range(1, TEAM_COUNT + 1)}

    for row in rows:
        pid = str(row["problem_id"])
        team_no = int(row["team_no"])
        if bool(row["correct"]):
            by_problem.setdefault(pid, []).append(team_no)
            if team_no in totals:
                totals[team_no] += 1

    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    standings = []
    previous_score = None
    previous_rank = 0
    for index, (team_no, score) in enumerate(ordered, start=1):
        if previous_score is None or score != previous_score:
            previous_rank = index
        standings.append({
            "rank": previous_rank,
            "team_no": team_no,
            "team_name": f"{team_no}팀",
            "score": score,
        })
        previous_score = score

    return {
        "team_count": TEAM_COUNT,
        "by_problem": by_problem,
        "standings": standings,
    }


def set_team_result(problem_id: int, team_no: int, correct: bool):
    if not get_problem(problem_id):
        return False, "문제를 찾을 수 없습니다."
    if team_no < 1 or team_no > TEAM_COUNT:
        return False, "팀 번호가 올바르지 않습니다."

    with DB_LOCK, db_connect() as conn:
        conn.execute(
            """
            INSERT INTO team_results (problem_id, team_no, correct, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(problem_id, team_no)
            DO UPDATE SET correct=excluded.correct, updated_at=CURRENT_TIMESTAMP
            """,
            (problem_id, team_no, 1 if correct else 0),
        )
        conn.commit()
    return True, None


def clear_team_results():
    with DB_LOCK, db_connect() as conn:
        conn.execute("DELETE FROM team_results")
        conn.commit()


def normalize_problem_order():
    """문제 순서를 1,2,3...으로 정리한다."""
    with DB_LOCK, db_connect() as conn:
        rows=conn.execute("SELECT id FROM problems ORDER BY sort_order ASC, id ASC").fetchall()
        for idx,row in enumerate(rows,start=1):
            conn.execute("UPDATE problems SET sort_order=? WHERE id=?",(idx,row["id"]))
        conn.commit()

def move_problem(problem_id:int,direction:str):
    """문제관리 화면에서 문제를 한 칸 위/아래로 이동한다."""
    normalize_problem_order()
    with DB_LOCK, db_connect() as conn:
        rows=conn.execute("SELECT id,sort_order FROM problems ORDER BY sort_order ASC,id ASC").fetchall()
        ids=[r["id"] for r in rows]
        if problem_id not in ids:return False,"문제를 찾을 수 없습니다."
        if direction not in ("up","down"):return False,"이동 방향이 올바르지 않습니다."
        i=ids.index(problem_id); j=i-1 if direction=="up" else i+1
        if j<0 or j>=len(rows):return True,None
        a,b=rows[i],rows[j]
        conn.execute("UPDATE problems SET sort_order=? WHERE id=?",(b["sort_order"],a["id"]))
        conn.execute("UPDATE problems SET sort_order=? WHERE id=?",(a["sort_order"],b["id"]))
        conn.commit()
    return True,None


def ensure_selected_problem():
    with STATE_LOCK:
        current = STATE["problem_id"]
    if current and get_problem(current):
        return
    problems = get_all_problems()
    if problems:
        with STATE_LOCK:
            STATE["problem_id"] = problems[0]["id"]
            STATE["phase"] = "ready"
            STATE["revision"] += 1


# 관객/진행자 화면이 공통으로 읽는 현재 게임 상태.
def public_state():
    ensure_selected_problem()
    with STATE_LOCK:
        snapshot = dict(STATE)
    p = get_problem(snapshot["problem_id"])
    if p:
        # DB의 원본 limit_seconds는 보존하고, 현재 GM 선택값만 화면에 전달한다.
        p = dict(p)
        p["limit_seconds"] = snapshot.get("selected_limit_seconds", 30)
    if not p:
        return {"phase": "idle", "problem": None, "revision": snapshot["revision"], "server_time": time.time()}
    problems = get_all_problems()
    ids = [x["id"] for x in problems]
    try:
        idx = ids.index(p["id"])
    except ValueError:
        idx = 0
    return {
        "phase": snapshot["phase"],
        "problem": p,
        "problem_number": idx + 1,
        "problem_count": len(problems),
        "started_at": snapshot["started_at"],
        "revision": snapshot["revision"],
        "server_time": time.time(),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "AnagramGame/1.0"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    def _send_json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _serve_file(self, filename):
        path = (STATIC_DIR / filename).resolve()
        if not str(path).startswith(str(STATIC_DIR.resolve())) or not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/controller"):
            return self._serve_file("controller.html")
        if path == "/manage":
            return self._serve_file("manage.html")
        if path == "/screen":
            return self._serve_file("screen.html")
        if path == "/common.css":
            return self._serve_file("common.css")
        # --------------------------------------------------------
        # 포스터 이미지 제공
        # DB에는 파일명만 저장하고 실제 이미지는 static/posters에 둔다.
        # 예: poster_filename="hangun.jpg" -> /posters/hangun.jpg
        # --------------------------------------------------------
        if path.startswith("/posters/"):
            filename = unquote(path[len("/posters/"):])
            # 폴더 탈출(..) 방지: 파일명만 허용
            safe_name = os.path.basename(filename)
            poster_path = STATIC_DIR / "posters" / safe_name
            if not safe_name or not poster_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            ext = poster_path.suffix.lower()
            mime = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }.get(ext, "application/octet-stream")
            data = poster_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/problems":
            return self._send_json({"problems": get_all_problems()})
        if path == "/api/state":
            return self._send_json(public_state())
        if path == "/api/results":
            return self._send_json(get_results())
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self._read_json()
        except Exception:
            return self._send_json({"error": "잘못된 JSON입니다."}, 400)

        if path == "/api/problems":
            return self.create_problem(data)
        if path == "/api/validate":
            return self._send_json(inventory_diff(data.get("source", ""), data.get("answer", "")))
        # 문제관리의 ↑/↓ 버튼이 호출하는 순서 변경 API
        if path == "/api/problems/move":
            try:
                problem_id=int(data.get("problem_id",0) or 0)
            except Exception:
                return self._send_json({"error":"문제 번호가 올바르지 않습니다."},400)
            ok,error=move_problem(problem_id,str(data.get("direction","")))
            if not ok:return self._send_json({"error":error},400)
            return self._send_json({"problems":get_all_problems()})

        if path == "/api/state/select":
            pid = int(data.get("problem_id", 0) or 0)
            if not get_problem(pid):
                return self._send_json({"error": "문제를 찾을 수 없습니다."}, 404)
            with STATE_LOCK:
                STATE.update(problem_id=pid, phase="ready", started_at=None)
                STATE["revision"] += 1
            return self._send_json(public_state())
        if path == "/api/state/start":
            ensure_selected_problem()
            try:
                requested_limit = int(data.get("limit_seconds", STATE.get("selected_limit_seconds", 30)))
            except (TypeError, ValueError):
                requested_limit = 30
            if requested_limit not in (30, 60):
                return self._send_json({"error": "제한시간은 30초 또는 60초만 선택할 수 있습니다."}, 400)
            with STATE_LOCK:
                STATE["selected_limit_seconds"] = requested_limit
                STATE["phase"] = "running"
                STATE["started_at"] = time.time()
                STATE["revision"] += 1
            return self._send_json(public_state())
        if path == "/api/state/reveal":
            ensure_selected_problem()
            with STATE_LOCK:
                STATE["phase"] = "reveal"
                STATE["revision"] += 1
            return self._send_json(public_state())
        if path == "/api/state/reset":
            # '대기 화면으로'는 게임을 처음부터 다시 준비하는 버튼이다.
            # 점수 기록은 유지하고 문제 위치만 문제 01로 되돌린다.
            problems = get_all_problems()
            first_id = problems[0]["id"] if problems else None
            with STATE_LOCK:
                STATE["problem_id"] = first_id
                STATE["phase"] = "ready" if first_id else "idle"
                STATE["started_at"] = None
                STATE["revision"] += 1
            return self._send_json(public_state())
        if path == "/api/state/next":
            ensure_selected_problem()
            problems = get_all_problems()
            ids = [p["id"] for p in problems]
            with STATE_LOCK:
                current_id = STATE.get("problem_id")
            try:
                current_index = ids.index(current_id)
            except ValueError:
                current_index = -1

            if current_index >= len(ids) - 1:
                return self._send_json({
                    "error": "마지막 문제입니다.",
                    "is_last": True,
                    "state": public_state(),
                }, 409)

            next_id = ids[current_index + 1]
            with STATE_LOCK:
                STATE.update(problem_id=next_id, phase="ready", started_at=None)
                STATE["revision"] += 1
            return self._send_json(public_state())
        if path == "/api/state/results":
            ensure_selected_problem()
            with STATE_LOCK:
                STATE["phase"] = "results"
                STATE["started_at"] = None
                STATE["revision"] += 1
            payload = public_state()
            payload["results"] = get_results()
            return self._send_json(payload)
        if path == "/api/results/set":
            try:
                pid = int(data.get("problem_id", 0) or 0)
                team_no = int(data.get("team_no", 0) or 0)
            except Exception:
                return self._send_json({"error": "잘못된 문제/팀 번호입니다."}, 400)
            ok, error = set_team_result(pid, team_no, bool(data.get("correct", False)))
            if not ok:
                return self._send_json({"error": error}, 400)
            return self._send_json(get_results())
        if path == "/api/results/reset":
            clear_team_results()
            return self._send_json(get_results())
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_PUT(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/problems/(\d+)", path)
        if not m:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            data = self._read_json()
        except Exception:
            return self._send_json({"error": "잘못된 JSON입니다."}, 400)
        return self.update_problem(int(m.group(1)), data)

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/problems/(\d+)", path)
        if not m:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        pid = int(m.group(1))
        with DB_LOCK, db_connect() as conn:
            exists = conn.execute("SELECT id FROM problems WHERE id = ?", (pid,)).fetchone()
            if not exists:
                return self._send_json({"error": "문제를 찾을 수 없습니다."}, 404)
            conn.execute("DELETE FROM team_results WHERE problem_id = ?", (pid,))
            conn.execute("DELETE FROM problems WHERE id = ?", (pid,))
            conn.commit()
        with STATE_LOCK:
            if STATE["problem_id"] == pid:
                STATE["problem_id"] = None
                STATE["phase"] = "idle"
                STATE["started_at"] = None
                STATE["revision"] += 1
        ensure_selected_problem()
        return self._send_json({"ok": True})

    def validate_payload(self, data):
        source = str(data.get("source", "")).strip()
        answer = str(data.get("answer", "")).strip()
        if not source or not answer:
            return None, "애너그램과 정답은 필수입니다."
        diff = inventory_diff(source, answer)
        if not diff["ok"]:
            return None, {"message": "자모가 일치하지 않습니다.", **diff}
        # 모든 애너그램 문제의 제한시간은 30초로 통일한다.
        limit_seconds = 30
        clean = {
            "source": source,
            "answer": answer,
            "shop_name": str(data.get("shop_name", "")).strip(),
            "play_time": str(data.get("play_time", "")).strip(),
            "official_difficulty": str(data.get("official_difficulty", "")).strip(),
            "genre": str(data.get("genre", "")).strip(),
            "poster_filename": str(data.get("poster_filename", "")).strip(),
            "limit_seconds": limit_seconds,
        }
        return clean, None

    def create_problem(self, data):
        clean, error = self.validate_payload(data)
        if error:
            return self._send_json({"error": error}, 400)
        with DB_LOCK, db_connect() as conn:
            # 새 문제는 문제은행 맨 마지막 순서로 추가한다.
            max_order = conn.execute("SELECT COALESCE(MAX(sort_order),0) AS m FROM problems").fetchone()["m"]
            cur = conn.execute(
                """
                INSERT INTO problems
                (source, answer, shop_name, play_time, official_difficulty, genre, poster_filename, limit_seconds, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (clean["source"], clean["answer"], clean["shop_name"], clean["play_time"], clean["official_difficulty"], clean["genre"], clean["poster_filename"], clean["limit_seconds"], max_order + 1),
            )
            conn.commit()
            pid = cur.lastrowid
        return self._send_json({"problem": get_problem(pid)}, 201)

    def update_problem(self, pid, data):
        if not get_problem(pid):
            return self._send_json({"error": "문제를 찾을 수 없습니다."}, 404)
        clean, error = self.validate_payload(data)
        if error:
            return self._send_json({"error": error}, 400)
        with DB_LOCK, db_connect() as conn:
            conn.execute(
                """
                UPDATE problems
                SET source=?, answer=?, shop_name=?, play_time=?, official_difficulty=?, genre=?, poster_filename=?, limit_seconds=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (clean["source"], clean["answer"], clean["shop_name"], clean["play_time"], clean["official_difficulty"], clean["genre"], clean["poster_filename"], clean["limit_seconds"], pid),
            )
            conn.commit()
        with STATE_LOCK:
            if STATE["problem_id"] == pid:
                STATE["revision"] += 1
        return self._send_json({"problem": get_problem(pid)})


def main():
    init_db()
    ensure_selected_problem()
    print(f"\nAnagram Game running: http://127.0.0.1:{PORT}")
    print(f"  진행자: http://127.0.0.1:{PORT}/controller")
    print(f"  문제관리: http://127.0.0.1:{PORT}/manage")
    print(f"  관객화면: http://127.0.0.1:{PORT}/screen\n")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
