"""credentials 総当たり特定ジョブ (GUI からサブプロセスとして起動される)。

判定方式 (v1.0.4 でライブラリ直叩きプローブから変更):
- 旧方式は DTCPClient.stream() に TimeRange(0-3000ms) を常時指定し、対象録画は
  iter_recordings() の先頭 (original_resource が無い場合は resources[0] へ
  フォールバック) を使うプローブだった。本番 nasne で候補50件が全て
  DTCPError となり全滅したが、例外メッセージを捨てる設計だったため
  原因の切り分けができなかった。CLI の通常 Stream とは条件が揃っておらず
  (TimeRange 常時指定 / リソース選択方法 / 「3秒受信し切る」成功判定)、
  偽陰性の疑いが強い。
- 新方式は候補ごとに一時 data-dir へ候補を credentials.env として配置し、
  通常の Stream 保存と全く同じ pydtcpip CLI の stream コマンド
  (--server + --id、時間範囲なし) をサブプロセスで実行する。
  stdout に復号済みメディアデータが流れ始めた時点で「AKE 通過 + データ受信」
  と判定して成功とし、プロセスを停止する (受信データは一時ファイルごと破棄)。
- Stream はコピー回数を消費しない。Move は絶対に使わない。
- 候補ごとに一時 data-dir を分けて SRM の混線を防ぐ。
- 証明書・秘密鍵の値は標準出力・ログに出さない。CLI の stderr は末尾の
  エラー要約のみを取り出し、長い16進文字列はマスクしてから出す。

再開仕様 (v1.0.5):
- 候補ごとの判定結果 (ファイル名 -> OK/NG と実施日時だけ。値は入れない) を
  /data/credtest_progress.json に試行の都度保存する。
- 起動時は保存済み NG 候補をスキップして未試行分から再開する。
  進捗が現在の候補集合 (ファイル名・サイズ・更新日時の指紋) や対象機器と
  一致しない場合は自動リセットして最初から試す。
- 全件試行が完了した時点 (全滅でも、勝者確定でも) で進捗はクリアされ、
  次回は最初から試せる。
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CANDIDATES_DIR = DATA_DIR / "candidates"
DEST = DATA_DIR / "credentials.env"
PROGRESS_PATH = DATA_DIR / "credtest_progress.json"
TRIAL_INTERVAL_SEC = 2.0
STREAM_TIMEOUT_SEC = 30.0
POLL_INTERVAL_SEC = 0.25

# 証明書 (176桁) / 秘密鍵 (40桁) らしき長い16進文字列はログに出さない
_HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")


def log(*args):
    print(*args, flush=True)


# ---------------------------------------------------------------- progress
def candidates_fingerprint(cands: list[Path]) -> str:
    """候補集合の指紋 (ファイル名・サイズ・更新日時)。app.py 側と同一方式にする。"""
    h = hashlib.sha256()
    for p in cands:
        try:
            st = p.stat()
            h.update(f"{p.name}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
        except OSError:
            h.update(f"{p.name}\0?\0?\n".encode())
    return h.hexdigest()


def load_progress() -> dict | None:
    try:
        data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_progress(progress: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PROGRESS_PATH.with_name(PROGRESS_PATH.name + ".tmp")
        tmp.write_text(json.dumps(progress, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, PROGRESS_PATH)
    except OSError:
        pass  # 進捗が保存できなくても試行自体は続ける


def clear_progress() -> None:
    try:
        PROGRESS_PATH.unlink()
    except OSError:
        pass


def _sanitize(text: str) -> str:
    return _HEX_RUN.sub("***", text)


def _error_summary(err_path: Path) -> str:
    """CLI の stderr から末尾のエラー行だけを要約として取り出す (値はマスク)。"""
    try:
        lines = [
            ln.strip()
            for ln in err_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
    except OSError:
        return ""
    if not lines:
        return ""
    return _sanitize(lines[-1])[:200]


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _trial(server_url: str, recording_id: str, cand: Path) -> tuple[bool, str]:
    """候補1件を実 CLI Stream で試す。(成否, 結果要約) を返す。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="credtest-"))
    try:
        cred = tmpdir / "credentials.env"
        shutil.copyfile(cand, cred)
        os.chmod(cred, 0o600)
        out_path = tmpdir / "probe.m2ts"
        err_path = tmpdir / "stderr.txt"
        argv = [
            "pydtcpip", "--data-dir", str(tmpdir),
            "stream", "--server", server_url, "--id", recording_id,
        ]
        with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
            proc = subprocess.Popen(argv, stdout=out_f, stderr=err_f)
            deadline = time.monotonic() + STREAM_TIMEOUT_SEC
            received = 0
            while time.monotonic() < deadline:
                if out_path.exists():
                    received = out_path.stat().st_size
                if received > 0 or proc.poll() is not None:
                    break
                time.sleep(POLL_INTERVAL_SEC)
            if out_path.exists():
                received = out_path.stat().st_size
            if received > 0:
                # stdout に書かれるのは復号済みデータのみ。
                # 1 バイトでも流れれば AKE 通過 + 復号開始が確定する
                _stop(proc)
                return True, f"実Stream受信開始 (AKE通過, {received} bytes 受信時点で停止)"
            if proc.poll() is None:
                _stop(proc)
                return False, f"タイムアウト ({STREAM_TIMEOUT_SEC:.0f}秒以内にデータ受信なし)"
            summary = _error_summary(err_path)
            return False, summary or f"CLI がデータ受信なく終了 (rc={proc.returncode})"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _pick_recording(server_url: str) -> tuple[str, str] | None:
    """判定に使う録画を1件選ぶ (ID は CLI の --id にそのまま渡す)。"""
    from pydtcpip import DLNAClient

    async with DLNAClient(timeout=15.0) as dlna:
        server = await dlna.get_server(server_url)
        async for recording in server.iter_recordings():
            return recording.id, recording.title or "(無題)"
    return None


def run(server_url: str) -> int:
    candidates = sorted(CANDIDATES_DIR.glob("*.env"))
    if not candidates:
        log(f"候補がありません: {CANDIDATES_DIR} に *.env を置いてください")
        return 2
    log(f"候補 {len(candidates)} 件を試します (対象機器: {server_url})")
    log("判定方式: 通常保存と同じ pydtcpip CLI の実 Stream (データが流れ始めたら成功)")

    # ---- 前回進捗の読み戻し (候補集合か対象機器が変わっていたら自動リセット)
    fingerprint = candidates_fingerprint(candidates)
    progress = load_progress()
    results: dict[str, dict] = {}
    if progress is not None:
        if progress.get("fingerprint") == fingerprint and progress.get("server") == server_url:
            results = progress.get("results") or {}
        else:
            log("進捗リセット: 候補ファイルの構成または対象機器が前回と違うため、最初から試します")
            clear_progress()
    progress = {
        "fingerprint": fingerprint,
        "server": server_url,
        "results": results,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    done_ng = [c for c in candidates if results.get(c.name, {}).get("result") == "NG"]
    remaining = [c for c in candidates if results.get(c.name, {}).get("result") != "NG"]
    if done_ng:
        log(f"再開: NG 済み {len(done_ng)} 件をスキップし、残り {len(remaining)} 件から試します")
    if not remaining:
        log("全滅: 前回の進捗で全候補が NG 済みでした (credentials.env は変更していません)")
        clear_progress()
        return 1

    try:
        picked = asyncio.run(_pick_recording(server_url))
    except Exception as e:  # 機器への接続自体が失敗した場合など。値は出さない
        log(f"エラー: 機器へ接続できませんでした ({type(e).__name__})")
        return 2
    if picked is None:
        log("判定に使える録画が見つかりませんでした")
        return 2
    recording_id, title = picked
    log(f"判定対象の録画: {title}")

    total = len(candidates)
    for j, cand in enumerate(remaining):
        i = len(done_ng) + j + 1  # 全体での位置 (表示用)
        log(f"[{i}/{total}] {cand.name} ... 試行中")
        try:
            ok, detail = _trial(server_url, recording_id, cand)
        except Exception as e:  # CLI 起動失敗など。値は出さない
            ok, detail = False, f"試行エラー ({type(e).__name__})"
        if ok:
            log(f"[{i}/{total}] {cand.name} ... OK ({detail})")
            shutil.copyfile(cand, DEST)
            os.chmod(DEST, 0o600)
            log(f"特定完了: {cand.name} を credentials.env に設定しました")
            clear_progress()
            return 0
        log(f"[{i}/{total}] {cand.name} ... NG ({detail})")
        results[cand.name] = {"result": "NG", "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        progress["updated"] = results[cand.name]["at"]
        save_progress(progress)
        if j < len(remaining) - 1:
            time.sleep(TRIAL_INTERVAL_SEC)

    log("全滅: 実Streamでデータ受信できた候補はありませんでした (credentials.env は変更していません)")
    clear_progress()
    return 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True, help="機器の description URL")
    args = parser.parse_args()
    sys.exit(run(args.server))


if __name__ == "__main__":
    main()
