"""Хранилище библиотеки на Google Диске (через rclone, remote «gdrive», папка Scout).

- Видео эфира после расшифровки уходит на Диск, на сервере удаляется (место не бесконечное)
- Вся библиотека разведок раз в час копируется на Диск — и общий архив команды, и резервная копия
- Ссылка на папку разведки на Диске пишется в meta.json (drive_url) — команда открывает её из панели
"""
import asyncio
import json
import time
import logging
import os
import shutil

from .config import INVESTIGATIONS_DIR

log = logging.getLogger("scout.storage")

REMOTE = os.getenv("SCOUT_DRIVE_REMOTE", "gdrive:Scout")
PRIVATE_EXCLUDES = ("--exclude", "*.session*", "--exclude", "browser_state.json", "--exclude", "accounts.json",
                    "--exclude-if-present", ".private")
SYNC_EVERY = 60 * 60


def enabled() -> bool:
    return shutil.which("rclone") is not None and os.getenv("SCOUT_DRIVE", "1") == "1"


async def _rclone(*args: str, timeout: int = 6 * 3600) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec("rclone", *args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "timeout"
    text = "\n".join(l for l in out.decode(errors="replace").splitlines() if "client_id" not in l)
    return proc.returncode, text


async def folder_url(name: str) -> str:
    """Ссылка на папку разведки на Google Диске."""
    code, out = await _rclone("lsjson", REMOTE, "--dirs-only", timeout=120)
    if code:
        return ""
    for d in json.loads(out or "[]"):
        if d.get("Name") == name and d.get("ID"):
            return f"https://drive.google.com/drive/folders/{d['ID']}"
    return ""


async def file_url(folder: str, filename: str) -> str:
    """Прямая ссылка на файл на Google Диске (folder — путь внутри папки Scout)."""
    code, out = await _rclone("lsjson", f"{REMOTE}/{folder}", "--files-only", "--include", filename, timeout=120)
    if code:
        return ""
    for f in json.loads(out or "[]"):
        if f.get("Name") == filename and f.get("ID"):
            return f"https://drive.google.com/file/d/{f['ID']}/view"
    return ""


async def push(name: str) -> bool:
    """Скопировать разведку на Диск (только новое/изменённое) и запомнить ссылку на папку."""
    src = INVESTIGATIONS_DIR / name
    # Папка на Диске открыта по ссылке — секреты агента туда не выгружаем:
    # browser_state.json (вход в кабинеты школ) и письма с логином/паролем (папки с меткой .private)
    code, out = await _rclone("copy", str(src), f"{REMOTE}/{name}", *PRIVATE_EXCLUDES,
                              "--transfers", "4", "--drive-chunk-size", "64M")
    if code:
        log.warning("Не удалось выгрузить %s на Диск: %s", name, out[-300:])
        return False
    meta_p = src / "meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    if not meta.get("drive_url"):
        meta["drive_url"] = await folder_url(name)
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        await _rclone("copy", str(meta_p), f"{REMOTE}/{name}", timeout=120)
    return True


KEEP_HOURS = 24  # сутки видео лежит и на сервере (быстро смотреть, перерасшифровать), потом — только на Диске


async def offload_video(inv, rel: str = "webinar", keep_hours: float = KEEP_HOURS) -> None:
    """Видео эфира → Диск; на сервере удаляем, когда файлу больше keep_hours.
    В state.json остаётся пометка, где оно теперь."""
    if not enabled():
        return
    st_p = inv.path / rel / "state.json"
    st = json.loads(st_p.read_text(encoding="utf-8"))
    video = inv.path / (st.get("video") or "")
    if not st.get("video") or not video.is_file():
        return
    size_mb = video.stat().st_size / 2**20
    age_h = (time.time() - video.stat().st_mtime) / 3600
    if not st.get("drive_copy"):
        inv.log_event("storage", "upload", f"Выгружаю видео эфира на Google Диск ({size_mb:.0f} МБ)")
    if not await push(inv.path.name):
        inv.log_event("storage", "error", "Видео на Google Диск выгрузить не удалось — осталось на сервере")
        return
    # Убеждаемся, что файл на Диске целиком, и только потом удаляем локально
    code, _ = await _rclone("check", str(video.parent), f"{REMOTE}/{inv.path.name}/{rel}",
                            "--include", video.name, "--one-way", "--size-only", timeout=600)
    if code:
        inv.log_event("storage", "error", "Проверка видео на Диске не прошла — локальную копию не удаляю")
        return
    if not st.get("drive_file"):
        st["drive_file"] = await file_url(f"{inv.path.name}/{rel}", video.name)
        st_p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    if age_h < keep_hours:
        if not st.get("drive_copy"):
            st["drive_copy"] = True
            st_p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
            inv.log_event("storage", "uploaded", f"Видео эфира на Google Диске; с сервера удалю через {keep_hours:.0f} ч")
        return
    video.unlink()
    st = json.loads(st_p.read_text(encoding="utf-8"))
    st["video_on_drive"] = True
    st_p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    meta = json.loads((inv.path / "meta.json").read_text(encoding="utf-8"))
    inv.log_event("storage", "uploaded", "Видео эфира на Google Диске, на сервере удалено",
                  url=meta.get("drive_url", ""))
    await push(inv.path.name)  # обновлённый state.json тоже на Диск


async def _cleanup_videos():
    """Видео эфиров старше суток — проверяем, что они на Диске, и удаляем с сервера."""
    from .investigation import Investigation
    for st_p in INVESTIGATIONS_DIR.glob("*/webinar*/state.json"):
        try:
            st = json.loads(st_p.read_text(encoding="utf-8"))
            video = st_p.parent.parent / (st.get("video") or "")
            if not st.get("video") or st.get("video_on_drive") or not video.is_file():
                continue
            if st.get("status") in ("starting", "checkin", "waiting", "live", "downloading"):
                continue  # эфир ещё пишется
            if st.get("night_transcribe"):
                continue  # ждёт ночной расшифровки — увезём на Диск после неё
            tr = st_p.parent / "transcript_state.json"
            if tr.exists() and json.loads(tr.read_text(encoding="utf-8")).get("status") == "running":
                continue  # расшифровка читает файл
            if (time.time() - video.stat().st_mtime) / 3600 >= KEEP_HOURS:
                await offload_video(Investigation(st_p.parent.parent), st_p.parent.name)
        except Exception:
            log.exception("Очистка видео %s упала", st_p)


async def sync_loop():
    """Раз в час — вся библиотека на Диск (rclone copy передаёт только новое)."""
    if not enabled():
        log.info("Google Диск не настроен (нет rclone) — синхронизация выключена")
        return
    while True:
        try:
            for d in sorted(INVESTIGATIONS_DIR.iterdir()):
                if d.is_dir():
                    await push(d.name)
            log.info("Библиотека синхронизирована с Google Диском")
            await _cleanup_videos()
        except Exception:
            log.exception("Синхронизация с Диском упала")
        await asyncio.sleep(SYNC_EVERY)
