"""nasne-dtcp Web GUI (ボタン+ログ型 MVP)。

- 認証: GUI_TOKEN 環境変数が設定されていればログイン必須 (Cookie / Bearer)。
  未設定なら警告付きで開放する (LAN 内利用前提)。
- 機器発見・番組一覧は pydtcpip ライブラリで取得する。
- 転送 (Stream 保存 / Move) と credentials 総当たり特定は CLI / 専用スクリプトの
  サブプロセスをジョブとして実行し、ログをポーリング表示する。
- credentials.env の中身 (証明書・秘密鍵) は画面・ログに絶対に出さない。
  設定表示は「有無と桁数チェック結果」だけ。
- ジョブのメタ情報とログは /data/jobs/ に永続化し、再起動後に読み戻す
  (実行中だったジョブは interrupted 表示。再実行はしない)。
- credtest の判定進捗は /data/credtest_progress.json に保存され、
  次回は NG 済み候補をスキップして再開する (credtest.py 側で管理)。
- Stream / Move ジョブは出力ファイルのサイズをポーリングして転送進捗
  (受信量・速度・経過時間、総サイズが分かれば進捗率) を保持し、
  ジョブ詳細でライブ表示する (CLI は転送中にログを出さないため)。
"""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
OUT_DIR = Path(os.environ.get("OUT_DIR", "/out"))
GUI_TOKEN = os.environ.get("GUI_TOKEN", "")
GUI_PORT = int(os.environ.get("GUI_PORT", "8580"))
COOKIE_NAME = "nasne_gui_token"
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="nasne-dtcp GUI")


# ---------------------------------------------------------------- auth
def is_authed(request: Request) -> bool:
    if not GUI_TOKEN:
        return True
    if request.cookies.get(COOKIE_NAME) == GUI_TOKEN:
        return True
    auth = request.headers.get("authorization", "")
    return auth == f"Bearer {GUI_TOKEN}"


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if GUI_TOKEN and request.url.path.startswith("/api/") and request.url.path != "/api/login":
        if not is_authed(request):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


class LoginBody(BaseModel):
    token: str


@app.post("/api/login")
async def login(body: LoginBody):
    if not GUI_TOKEN:
        return {"ok": True, "token_required": False}
    if body.token != GUI_TOKEN:
        raise HTTPException(status_code=403, detail="トークンが違います")
    resp = JSONResponse({"ok": True, "token_required": True})
    resp.set_cookie(COOKIE_NAME, GUI_TOKEN, httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------- status
HEX = set("0123456789abcdefABCDEF")


def credentials_status() -> dict:
    path = DATA_DIR / "credentials.env"
    if not path.exists():
        return {"exists": False, "ok": False, "cert_hex_len": None, "key_hex_len": None,
                "detail": "credentials.env がありません"}
    cert_len = key_len = None
    cert_hex = key_hex = False
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("PYDTCPIP_CERTIFICATE="):
                v = line.split("=", 1)[1].strip()
                cert_len, cert_hex = len(v), bool(v) and all(c in HEX for c in v)
            elif line.startswith("PYDTCPIP_PRIVATE_KEY="):
                v = line.split("=", 1)[1].strip()
                key_len, key_hex = len(v), bool(v) and all(c in HEX for c in v)
    except OSError:
        return {"exists": True, "ok": False, "cert_hex_len": None, "key_hex_len": None,
                "detail": "credentials.env を読めませんでした"}
    ok = cert_len == 176 and cert_hex and key_len == 40 and key_hex
    detail = "形式OK (証明書176桁 / 秘密鍵40桁)" if ok else "桁数または16進形式が不正です"
    return {"exists": True, "ok": ok, "cert_hex_len": cert_len, "key_hex_len": key_len,
            "detail": detail}


def candidates_list() -> list[str]:
    d = DATA_DIR / "candidates"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.glob("*.env"))


def mount_source(path: Path) -> str | None:
    """/proc/self/mountinfo から、そのパスの割り当て元 (ホスト側パス) を引く。
    bind マウントでは root フィールドにホスト側の実パスが載ることが多い。
    引けない場合は None。"""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    target = str(path)
    best = None
    for line in lines:
        parts = line.split()
        if len(parts) < 5:
            continue
        root, mount_point = parts[3], parts[4]
        mp = mount_point.replace("\\040", " ")
        if target == mp or target.startswith(mp.rstrip("/") + "/"):
            if best is None or len(mp) > len(best[0]):
                best = (mp, root.replace("\\040", " "))
    if best is None:
        return None
    root = best[1]
    if not root.startswith("/") or root == "/":
        return None
    if best[0] != target:
        root = root.rstrip("/") + target[len(best[0]):]
    return root


# 話数・日付・マークなど「回ごとの部分」を落としてシリーズ名を推定する。
# タイトル文字列ベースのヒューリスティクスであり、表記ゆれは寄せきれない。
_EPISODE_PATTERNS = [
    r"[＃#♯]\s*[0-9０-９]+",
    r"第\s*[0-9０-９]+\s*[話回夜幕]",
    r"その\s*[0-9０-９]+",
    r"\([0-9０-９]{1,2}/[0-9０-９]{1,2}\)",
    r"（[0-9０-９]{1,2}月[0-9０-９]{1,2}日）",
    r"[0-9０-９]{4}年[0-9０-９]{1,2}月[0-9０-９]{1,2}日",
]


def series_name(title: str) -> str:
    s = title or ""
    for pat in _EPISODE_PATTERNS:
        s = re.sub(pat, " ", s)
    s = re.sub(r"[🈑🈚🈯🈲🈳🈴🈵🈶🈷🈸🈹🈺]", " ", s)
    s = re.sub(r"[\s　・:：\-―#＃]+$", "", s.strip())
    s = re.sub(r"\s+", " ", s).strip()
    return s or (title or "(無題)").strip()


@app.get("/api/status")
async def status():
    return {
        "token_required": bool(GUI_TOKEN),
        "credentials": credentials_status(),
        "candidates": candidates_list(),
        "data_writable": os.access(DATA_DIR, os.W_OK),
        "out_writable": os.access(OUT_DIR, os.W_OK),
        "data_mount": mount_source(DATA_DIR),
        "out_mount": mount_source(OUT_DIR),
        "port": GUI_PORT,
    }


# ---------------------------------------------------------------- discover / recordings
def _protection_value(pv):
    if pv is None:
        return None
    if isinstance(pv, (int, float, str)):
        return pv
    v = getattr(pv, "value", None)
    if v is not None:
        return v
    if getattr(pv, "is_unlimited", False):
        return "無制限"
    return None


def _serialize_recording(r) -> dict:
    res = getattr(r, "original_resource", None)
    if res is None and getattr(r, "resources", None):
        res = r.resources[0]
    size = None
    if res is not None:
        for attr in ("cleartext_size", "size"):
            try:
                v = getattr(res, attr, None)
            except Exception:
                v = None
            if isinstance(v, (int, float)) and v > 0:
                size = int(v)
                break
    copies = None
    prot = getattr(r, "protection", None)
    if prot is not None:
        copies = _protection_value(getattr(prot, "remaining_copy_count", None))
    return {
        "id": r.id,
        "title": r.title or "(無題)",
        "series": series_name(r.title or ""),
        "date": getattr(r, "date", None),
        "duration": getattr(r, "duration", None),
        "scheduled_start": getattr(r, "scheduled_start_time", None),
        "scheduled_end": getattr(r, "scheduled_end_time", None),
        "channel": getattr(r, "channel_name", None),
        "size": size,
        "copies": copies,
        "write_status": str(getattr(r, "write_status", "") or ""),
    }


@app.get("/api/discover")
async def discover():
    try:
        from pydtcpip import DLNAClient

        async with DLNAClient(timeout=10.0) as dlna:
            servers = await dlna.discover(timeout=8.0)
        devices = []
        for s in servers:
            d = s.description
            profile = getattr(s, "profile", None)
            devices.append({
                "name": d.friendly_name,
                "manufacturer": d.manufacturer,
                "model": d.model_name,
                "description_url": d.location,
                "profile": getattr(profile, "name", None) or (str(profile) if profile else None),
            })
        if devices:
            # 見つかった機器を記憶し、次回は発見を待たずに表示できるようにする。
            # 0 件のときはキャッシュを消さない (一時的な発見失敗で記憶を失わないため)。
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                DEVICES_PATH.write_text(json.dumps(
                    {"devices": devices, "cached_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                    ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return {"devices": devices, "error": None}
    except Exception as e:
        return {"devices": [], "error": f"{type(e).__name__}: 機器発見に失敗しました"}


DEVICES_PATH = DATA_DIR / "devices.json"


@app.get("/api/devices")
async def cached_devices():
    """前回の発見結果 (キャッシュ)。2回目以降はこれで即選択できる。"""
    try:
        data = json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("devices"), list):
            return {"devices": data["devices"], "cached_at": data.get("cached_at")}
    except (OSError, ValueError):
        pass
    return {"devices": [], "cached_at": None}


async def _fetch_recordings_live(server: str) -> list:
    from pydtcpip import DLNAClient

    async with DLNAClient(timeout=15.0) as dlna:
        srv = await dlna.get_server(server)
        items = []
        async for r in srv.iter_recordings():
            items.append(_serialize_recording(r))
    return items


# ---------------------------------------------------------------- 番組一覧キャッシュ
# 番組一覧の全件取得は遅いので /data にキャッシュし、2回目以降は即表示する。
# キャッシュ表示時は裏で最新化し、UI は meta を見て差し替える。
REC_CACHE_PATH = DATA_DIR / "recordings_cache.json"
_rec_lock = threading.Lock()
_rec_refreshing: set = set()


def _load_rec_cache() -> dict:
    try:
        data = json.loads(REC_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_rec_cache(cache: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        REC_CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _background_refresh_recordings(server: str) -> None:
    with _rec_lock:
        if server in _rec_refreshing:
            return
        _rec_refreshing.add(server)

    def work():
        try:
            items = asyncio.run(_fetch_recordings_live(server))
            cache = _load_rec_cache()
            cache[server] = {"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "fetched_epoch": int(time.time()),
                             "recordings": items}
            _save_rec_cache(cache)
        except Exception:
            pass
        finally:
            with _rec_lock:
                _rec_refreshing.discard(server)

    threading.Thread(target=work, daemon=True).start()


def _out_file_index() -> list:
    """(stem, size) の一覧。/out 配下 (サブフォルダ含む) の .m2ts を走査する。"""
    out = []
    if OUT_DIR.is_dir():
        for p in OUT_DIR.rglob("*.m2ts"):
            try:
                out.append((p.stem, p.stat().st_size))
            except OSError:
                pass
    return out


def _downloaded_state(rec: dict, index: list):
    """保存済みファイル名の規則 (タイトル80字 - ID) で DL 済みを判定する。
    戻り値: "yes" = DL済み / "diff" = 同名ファイルはあるがサイズ不一致 / None = 未DL"""
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", rec.get("title") or "").strip()[:80] or "recording"
    rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(rec.get("id") or ""))[:40]
    stem = f"{base}-{rid}"
    sizes = [sz for (st, sz) in index if st == stem or st.startswith(stem + "-")]
    if not sizes:
        return None
    size = rec.get("size")
    if size and size not in sizes:
        return "diff"
    return "yes"


def _annotate_downloaded(items: list) -> list:
    index = _out_file_index()
    out = []
    for it in items:
        it = dict(it)
        it["downloaded"] = _downloaded_state(it, index)
        out.append(it)
    return out


# ---------------------------------------------------------------- 放送中判定
# 録画中 (放送中) の番組は DL しても途中までしか取れないため、判定して
# UI でバッジ表示・非表示・一括DL除外できるようにする。
# 判定材料: 予約の開始/終了時刻 (scheduled_*) があればそれを、
# 無ければ 放送開始 (date) + 長さ (duration) を使う。時刻が無タイムゾーンの
# 場合は nasne のローカル時刻 = JST として解釈する。
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    _JST = ZoneInfo("Asia/Tokyo")
except Exception:  # pragma: no cover
    _JST = timezone(timedelta(hours=9))


def _parse_dt(s):
    if not s:
        return None
    s = str(s).strip()
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y%m%dT%H%M%S",
                    "%Y-%m-%dT%H:%M", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_JST)
    return dt


def _parse_duration(s):
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"^(?:(\d+):)?([0-5]?\d):([0-5]\d)(?:\.\d+)?$", s)
    if m:
        return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    if s.isdigit():
        return int(s)
    return None


def _on_air(rec: dict, now: datetime):
    ss = _parse_dt(rec.get("scheduled_start"))
    se = _parse_dt(rec.get("scheduled_end"))
    if ss is not None and se is not None:
        return ss <= now < se
    start = _parse_dt(rec.get("date"))
    dur = _parse_duration(rec.get("duration"))
    if start is not None and dur is not None:
        # duration が「経過時間」で返る機器でも拾えるよう終了側に余裕を持たせる
        return start <= now < start + timedelta(seconds=dur + 180)
    return None


def _annotate_on_air(items: list) -> list:
    now = datetime.now(timezone.utc)
    out = []
    for it in items:
        it = dict(it)
        it["on_air"] = _on_air(it, now)
        out.append(it)
    return out


@app.get("/api/recordings")
async def recordings(server: str, force: int = 0):
    cache = _load_rec_cache()
    entry = cache.get(server)
    if entry and not force:
        # 前回取得から 60 秒以上空いていれば裏で最新化する
        if int(time.time()) - int(entry.get("fetched_epoch") or 0) > 60:
            _background_refresh_recordings(server)
        return {"recordings": _annotate_on_air(_annotate_downloaded(entry.get("recordings") or [])),
                "error": None, "source": "cache",
                "fetched_at": entry.get("fetched_at"),
                "refreshing": server in _rec_refreshing}
    try:
        items = await _fetch_recordings_live(server)
    except Exception as e:
        return {"recordings": [], "error": f"{type(e).__name__}: 番組一覧の取得に失敗しました"}
    cache[server] = {"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "fetched_epoch": int(time.time()),
                     "recordings": items}
    _save_rec_cache(cache)
    return {"recordings": _annotate_on_air(_annotate_downloaded(items)), "error": None,
            "source": "live", "fetched_at": cache[server]["fetched_at"],
            "refreshing": False}


@app.get("/api/recordings/meta")
async def recordings_meta(server: str):
    entry = _load_rec_cache().get(server) or {}
    return {"fetched_at": entry.get("fetched_at"),
            "refreshing": server in _rec_refreshing}


# ---------------------------------------------------------------- jobs
# ジョブは /data/jobs/<id>.json (メタ) と <id>.log (ログ追記) に永続化する。
# 起動時に読み戻すので、コンテナを再作成しても履歴とログが残る。
# 前回起動時に queued / running のまま終わっていたジョブは interrupted
# として表示する (自動再実行はしない)。
JOBS_DIR = DATA_DIR / "jobs"


class Job:
    def __init__(self, kind: str, title: str, job_id: str | None = None):
        self.id = job_id or uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.status = "queued"
        self.returncode = None
        self.created = time.strftime("%Y-%m-%d %H:%M:%S")
        self.started = None
        self.finished = None
        self.log: deque[str] = deque(maxlen=500)
        self.filename = None
        # キュー表示用: 単体ジョブは recording_id、一括DL は対象の {id, title} 一覧
        self.recording_id = None
        self.items_info: list = []
        self._file_lock = threading.Lock()
        # 転送進捗 (stream / move / batch のみ。メモリ上のみで永続化しない)
        self.total_size = None
        self.progress_size = 0
        self.progress_rate = 0.0
        self.progress_elapsed = 0.0
        # 一括DL の全体進捗
        self.batch_index = 0
        self.batch_total = 0
        self.batch_current = ""

    @property
    def meta_path(self) -> Path:
        return JOBS_DIR / f"{self.id}.json"

    @property
    def log_path(self) -> Path:
        return JOBS_DIR / f"{self.id}.log"

    def save_meta(self) -> None:
        try:
            JOBS_DIR.mkdir(parents=True, exist_ok=True)
            data = {
                "id": self.id, "kind": self.kind, "title": self.title,
                "status": self.status, "returncode": self.returncode,
                "created": self.created, "started": self.started,
                "finished": self.finished, "filename": self.filename,
                "recording_id": self.recording_id, "items_info": self.items_info,
            }
            tmp = self.meta_path.with_name(self.meta_path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.meta_path)
        except OSError:
            pass  # 永続化できなくてもジョブ自体はメモリで続行する

    def append_log(self, line: str) -> None:
        self.log.append(line)
        try:
            JOBS_DIR.mkdir(parents=True, exist_ok=True)
            with self._file_lock:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError:
            pass


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()


def _load_persisted_jobs() -> None:
    """起動時に /data/jobs から過去ジョブを読み戻す。"""
    try:
        meta_files = sorted(JOBS_DIR.glob("*.json"))
    except OSError:
        return
    metas = []
    for f in meta_files:
        try:
            metas.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    metas.sort(key=lambda m: str(m.get("created", "")))
    for meta in metas:
        if not meta.get("id") or not meta.get("kind"):
            continue
        job = Job(str(meta["kind"]), str(meta.get("title", "")), job_id=str(meta["id"]))
        job.status = str(meta.get("status", "done"))
        job.returncode = meta.get("returncode")
        job.created = str(meta.get("created", job.created))
        job.started = meta.get("started")
        job.finished = meta.get("finished")
        job.filename = meta.get("filename")
        job.recording_id = meta.get("recording_id")
        if isinstance(meta.get("items_info"), list):
            job.items_info = meta["items_info"]
        try:
            lines = job.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        job.log = deque(lines[-500:], maxlen=500)
        if job.status in ("queued", "running"):
            job.status = "interrupted"
            job.finished = job.finished or time.strftime("%Y-%m-%d %H:%M:%S")
            job.append_log("中断: GUI の再起動によりジョブは中断されました (自動再実行はしません)")
            job.save_meta()
        jobs[job.id] = job


_load_persisted_jobs()


# ---------------------------------------------------------------- 転送キュー
# nasne への転送 (stream / move / batch / credtest) は同時には走らせず、
# 追加された順に1本ずつ実行する。後から来たジョブは queued のまま待機する。
from queue import Queue as _JobQueue

_job_queue: _JobQueue = _JobQueue()


def _queue_worker() -> None:
    while True:
        fn, args = _job_queue.get()
        try:
            fn(*args)
        except Exception:
            pass
        finally:
            _job_queue.task_done()


threading.Thread(target=_queue_worker, daemon=True).start()


def _enqueue_job(job: Job, fn, args: tuple) -> None:
    with jobs_lock:
        pos = sum(1 for j in jobs.values() if j.status == "queued")
    if pos > 1:
        job.append_log(f"キュー待機: {pos} 番目です。前の転送が終わるまで待機します")
    else:
        job.append_log("キューに追加されました")
    _job_queue.put((fn, args))


def _queue_positions() -> dict:
    with jobs_lock:
        queued = sorted((j for j in jobs.values() if j.status == "queued"),
                        key=lambda j: j.created)
    return {j.id: i + 1 for i, j in enumerate(queued)}


def _safe_filename(title: str, recording_id: str) -> str:
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", title).strip()[:80] or "recording"
    rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", recording_id)[:40]
    name = f"{base}-{rid}.m2ts"
    if (OUT_DIR / name).exists():
        name = f"{base}-{rid}-{time.strftime('%Y%m%d%H%M%S')}.m2ts"
    return name


def _plain_filename(title: str, recording_id: str) -> str:
    """一括DL 用の決定的なファイル名 (衝突時の連番付けはしない)。"""
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", title).strip()[:80] or "recording"
    rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", recording_id)[:40]
    return f"{base}-{rid}.m2ts"


def _numbered_path(target_dir: Path, name: str) -> Path:
    """同名ファイルがある場合に -2, -3 と連番を付けたパスを返す。"""
    p = target_dir / name
    if not p.exists():
        return p
    stem, suffix = name[:-5], name[-5:]  # .m2ts
    n = 2
    while True:
        p = target_dir / f"{stem}-{n}{suffix}"
        if not p.exists():
            return p
        n += 1


def _safe_dirname(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip()[:60]
    return s or "series"


def _file_size(targets: list[Path]) -> int:
    size = 0
    for t in targets:
        try:
            if t.exists():
                size = max(size, t.stat().st_size)
        except OSError:
            pass
    return size


def _watch_progress(job: Job, proc: subprocess.Popen, targets: list[Path]) -> None:
    """転送中ジョブの出力ファイル (.part 含む) をポーリングし、
    累計受信サイズと直近数秒の平均速度をジョブに保持する。
    pydtcpip CLI は認証完了後、転送中はログを出さないため、これが
    「動いているか」を示す唯一の手がかりになる。"""
    started = time.monotonic()
    samples: deque[tuple[float, int]] = deque()
    while True:
        size = _file_size(targets)
        now = time.monotonic()
        if samples and size < samples[-1][1]:
            samples.clear()  # ファイルが作り直されたら計測をリセット
        samples.append((now, size))
        while len(samples) > 2 and now - samples[0][0] > 6.0:
            samples.popleft()
        job.progress_size = size
        job.progress_elapsed = now - started
        if len(samples) >= 2:
            dt = samples[-1][0] - samples[0][0]
            if dt > 0:
                job.progress_rate = (samples[-1][1] - samples[0][1]) / dt
        if proc.poll() is not None:
            break
        time.sleep(1.5)


def _run_job(job: Job, argv: list[str], stdout_path: Path | None) -> None:
    job.status = "running"
    job.started = time.strftime("%Y-%m-%d %H:%M:%S")
    job.save_meta()
    job.append_log(f"開始: {job.kind} {job.title}")
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    out_f = None
    try:
        if stdout_path is not None:
            out_f = open(stdout_path, "wb")
            proc = subprocess.Popen(argv, cwd=str(OUT_DIR), env=env,
                                    stdout=out_f, stderr=subprocess.PIPE,
                                    text=True, errors="replace")
        else:
            proc = subprocess.Popen(argv, cwd=str(OUT_DIR), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
        assert proc.stderr is not None or proc.stdout is not None
        stream = proc.stderr if stdout_path is not None else proc.stdout
        targets: list[Path] = []
        if stdout_path is not None:
            targets = [stdout_path]
        elif job.filename:
            targets = [OUT_DIR / job.filename, OUT_DIR / (job.filename + ".part")]
        if job.kind in ("stream", "move") and targets:
            threading.Thread(target=_watch_progress, args=(job, proc, targets),
                             daemon=True).start()
        for line in stream:  # type: ignore[union-attr]
            job.append_log(line.rstrip("\n"))
        job.returncode = proc.wait()
        if stdout_path is not None:
            out_f.close()
            size = stdout_path.stat().st_size if stdout_path.exists() else 0
            job.append_log(f"保存: {stdout_path.name} ({size} bytes)")
            if job.returncode == 0 and size == 0:
                job.returncode = 1
                job.append_log("失敗: 0 バイトしか受信できませんでした")
        job.status = "done" if job.returncode == 0 else "failed"
    except Exception as e:
        job.status = "failed"
        job.append_log(f"実行エラー: {type(e).__name__}")
    finally:
        if out_f is not None and not out_f.closed:
            out_f.close()
    job.append_log(f"終了: {job.status} (rc={job.returncode})")
    job.finished = time.strftime("%Y-%m-%d %H:%M:%S")
    job.save_meta()


def _run_batch_job(job: Job, server: str, items: list[dict], folder_mode: bool,
                   folder_name: str = "") -> None:
    """一括DL: 番組を1本ずつ順番に実 Stream で保存するキュージョブ。
    取得済み (同名+同サイズ) はスキップ表示して飛ばし、1本失敗しても
    次へ進む。同名でサイズが違う場合は連番を付けて別ファイルにする。"""
    job.status = "running"
    job.started = time.strftime("%Y-%m-%d %H:%M:%S")
    job.batch_total = len(items)
    job.save_meta()
    job.append_log(f"開始: batch 一括DL {len(items)} 件" +
                   (f" (フォルダ: {folder_name})" if folder_name else
                    " (シリーズフォルダ分け)" if folder_mode else ""))
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    ok_n = skip_n = fail_n = 0
    for idx, item in enumerate(items, 1):
        title = str(item.get("title") or "(無題)")
        rid = str(item.get("recording_id") or "")
        raw_size = item.get("size")
        size = raw_size if isinstance(raw_size, int) and raw_size > 0 else None
        job.batch_index = idx
        job.batch_current = title
        target_dir = OUT_DIR
        if folder_name:
            target_dir = OUT_DIR / _safe_dirname(folder_name)
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                job.append_log(f"[{idx}/{len(items)}] 失敗: フォルダを作成できませんでした: {target_dir.name}")
                fail_n += 1
                continue
        elif folder_mode:
            target_dir = OUT_DIR / _safe_dirname(series_name(title))
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                job.append_log(f"[{idx}/{len(items)}] 失敗: フォルダを作成できませんでした: {target_dir.name}")
                fail_n += 1
                continue
        name = _plain_filename(title, rid)
        dest = target_dir / name
        if dest.exists():
            if size is not None and dest.stat().st_size == size:
                job.append_log(f"[{idx}/{len(items)}] スキップ (取得済み): {title}")
                skip_n += 1
                continue
            if size is None:
                job.append_log(f"[{idx}/{len(items)}] スキップ (取得済み・サイズ不明のため名前のみで判定): {title}")
                skip_n += 1
                continue
            dest = _numbered_path(target_dir, name)
            job.append_log(f"[{idx}/{len(items)}] 同名・異サイズのため連番ファイルで保存します: {dest.name}")
        job.append_log(f"[{idx}/{len(items)}] 保存中: {title}")
        job.total_size = size
        job.progress_size = 0
        job.progress_rate = 0.0
        argv = ["pydtcpip", "--data-dir", str(DATA_DIR),
                "stream", "--server", server, "--id", rid]
        rc = 1
        try:
            with open(dest, "wb") as out_f:
                proc = subprocess.Popen(argv, cwd=str(OUT_DIR), env=env,
                                        stdout=out_f, stderr=subprocess.PIPE,
                                        text=True, errors="replace")
                threading.Thread(target=_watch_progress, args=(job, proc, [dest]),
                                 daemon=True).start()
                assert proc.stderr is not None
                for line in proc.stderr:
                    job.append_log(line.rstrip("\n"))
                rc = proc.wait()
        except Exception as e:
            job.append_log(f"実行エラー: {type(e).__name__}")
            rc = 1
        got = dest.stat().st_size if dest.exists() else 0
        if rc == 0 and got > 0:
            job.append_log(f"[{idx}/{len(items)}] 保存完了: {dest.name} ({got} bytes)")
            ok_n += 1
        else:
            job.append_log(f"[{idx}/{len(items)}] 失敗: {title} (rc={rc}, 受信 {got} bytes)")
            try:
                if dest.exists():
                    dest.unlink()
                    job.append_log("不完全なファイルは削除しました (再実行で取り直せます)")
            except OSError:
                pass
            fail_n += 1
    job.returncode = 0 if fail_n == 0 else 1
    job.status = "done" if fail_n == 0 else "failed"
    job.append_log(f"一括DL サマリ: 成功 {ok_n} / スキップ {skip_n} / 失敗 {fail_n}")
    job.append_log(f"終了: {job.status} (rc={job.returncode})")
    job.finished = time.strftime("%Y-%m-%d %H:%M:%S")
    job.save_meta()


class JobBody(BaseModel):
    kind: str
    server: str = ""
    recording_id: str = ""
    title: str = ""
    copies: object = None
    size: object = None
    confirm: bool = False
    items: list | None = None
    folder_mode: bool = False
    folder_name: str = ""


@app.post("/api/jobs")
async def create_job(body: JobBody):
    if body.kind not in ("stream", "move", "credtest", "batch"):
        raise HTTPException(status_code=400, detail="不明なジョブ種別です")
    if not body.server:
        raise HTTPException(status_code=400, detail="機器 (server) が未選択です")

    if body.kind == "batch":
        items = []
        for it in (body.items or []):
            if not isinstance(it, dict) or not it.get("recording_id"):
                continue
            sz = it.get("size")
            items.append({
                "recording_id": str(it["recording_id"]),
                "title": str(it.get("title") or "(無題)"),
                "size": sz if isinstance(sz, int) and sz > 0 else None,
            })
        if not items:
            raise HTTPException(status_code=400, detail="一括DLの対象がありません")
        job = Job("batch", f"一括DL {len(items)} 件")
        job.items_info = [{"id": it["recording_id"], "title": it["title"]} for it in items]
        with jobs_lock:
            jobs[job.id] = job
        job.save_meta()
        _enqueue_job(job, _run_batch_job,
                     (job, body.server, items, bool(body.folder_mode),
                      str(body.folder_name or "")))
        return {"job_id": job.id}

    if body.kind == "credtest":
        if not candidates_list():
            raise HTTPException(status_code=400, detail="候補がありません (/data/candidates/*.env)")
        job = Job("credtest", "credentials 総当たり特定")
        # cwd が /out になるため -m gui.credtest は使わずスクリプトを直接指定する
        argv = [sys.executable, str(BASE_DIR / "credtest.py"), "--server", body.server]
        with jobs_lock:
            jobs[job.id] = job
        job.save_meta()
        _enqueue_job(job, _run_job, (job, argv, None))
        return {"job_id": job.id}

    if not body.recording_id:
        raise HTTPException(status_code=400, detail="番組 (recording_id) が未選択です")
    if body.kind == "move" and not body.confirm:
        raise HTTPException(status_code=400,
                            detail="Move は確認チェックが必須です (コピー回数を消費します)")

    try:
        total_size = int(body.size) if body.size else None
    except (TypeError, ValueError):
        total_size = None
    if total_size is not None and total_size <= 0:
        total_size = None

    base = ["pydtcpip", "--data-dir", str(DATA_DIR)]
    if body.kind == "stream":
        filename = _safe_filename(body.title, body.recording_id)
        job = Job("stream", body.title)
        job.recording_id = body.recording_id
        job.filename = filename
        job.total_size = total_size
        argv = base + ["stream", "--server", body.server, "--id", body.recording_id]
        stdout_path: Path | None = OUT_DIR / filename
    else:  # move
        filename = _safe_filename(body.title, body.recording_id)
        job = Job("move", body.title)
        job.recording_id = body.recording_id
        job.filename = filename
        job.total_size = total_size
        argv = base + ["move", filename, "--server", body.server, "--id", body.recording_id, "--yes"]
        stdout_path = None
    with jobs_lock:
        jobs[job.id] = job
    job.save_meta()
    _enqueue_job(job, _run_job, (job, argv, stdout_path))
    return {"job_id": job.id}


@app.get("/api/jobs")
async def list_jobs():
    with jobs_lock:
        items = list(jobs.values())
    positions = _queue_positions()
    return {"jobs": [
        {"id": j.id, "kind": j.kind, "title": j.title, "status": j.status,
         "returncode": j.returncode, "created": j.created, "started": j.started,
         "finished": j.finished, "filename": j.filename,
         "queue_pos": positions.get(j.id),
         "recording_id": j.recording_id, "items_info": j.items_info}
        for j in reversed(items)
    ]}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="ジョブがありません")
    return {"id": job.id, "kind": job.kind, "title": job.title, "status": job.status,
            "returncode": job.returncode, "created": job.created,
            "started": job.started, "finished": job.finished,
            "filename": job.filename, "log": list(job.log),
            "queue_pos": _queue_positions().get(job.id),
            "progress": {
                "size": job.progress_size,
                "rate": job.progress_rate,
                "elapsed": job.progress_elapsed,
                "total": job.total_size,
                "percent": (min(100.0, job.progress_size * 100.0 / job.total_size)
                            if job.total_size else None),
                "batch_index": job.batch_index,
                "batch_total": job.batch_total,
                "batch_current": job.batch_current,
            }}


# ---------------------------------------------------------------- credtest progress
CREDTEST_PROGRESS_PATH = DATA_DIR / "credtest_progress.json"


def _candidates_fingerprint() -> str:
    """候補集合の指紋。credtest.py の candidates_fingerprint と同一方式。"""
    h = hashlib.sha256()
    for name in candidates_list():
        p = DATA_DIR / "candidates" / name
        try:
            st = p.stat()
            h.update(f"{p.name}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
        except OSError:
            h.update(f"{p.name}\0?\0?\n".encode())
    return h.hexdigest()


@app.get("/api/credtest/progress")
async def credtest_progress():
    cands = candidates_list()
    base = {"exists": False, "matches_current": False, "total_candidates": len(cands),
            "tried": 0, "ng_names": [], "updated": None, "server": None}
    try:
        data = json.loads(CREDTEST_PROGRESS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(data, dict):
        return base
    results = data.get("results") or {}
    ng_names = sorted(n for n, r in results.items()
                      if isinstance(r, dict) and r.get("result") == "NG")
    base.update({
        "exists": True,
        "matches_current": data.get("fingerprint") == _candidates_fingerprint(),
        "tried": len(ng_names),
        "ng_names": ng_names,
        "updated": data.get("updated"),
        "server": data.get("server"),
    })
    return base


@app.post("/api/credtest/reset")
async def credtest_reset():
    with jobs_lock:
        running = any(j.kind == "credtest" and j.status in ("queued", "running")
                      for j in jobs.values())
    if running:
        raise HTTPException(status_code=400, detail="総当たりの実行中はリセットできません")
    try:
        CREDTEST_PROGRESS_PATH.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        raise HTTPException(status_code=500, detail="進捗ファイルを削除できませんでした")
    return {"ok": True}


# ---------------------------------------------------------------- page
@app.get("/", response_class=HTMLResponse)
async def index():
    return (BASE_DIR / "index.html").read_text(encoding="utf-8")
