#!/usr/bin/env python3
"""Organize local CMS share STRM files using CMS recognize, rename, and category rules."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

CMS_BASE_URL = "http://127.0.0.1:9528"
COMPOSE_PATH = Path("/root/docker/cms/compose.yml")
CONFIG_PATH = Path("/root/docker/cms/share_organizer_config.json")
RAW_DIR = Path("/media/share_raw")
TARGET_DIR = Path("/media/share")

def map_container_path(p_str: str) -> Path:
    """No mapping needed: cms-updater mounts /data/media:/media the same as cms,
    so config paths are plain container paths used as-is."""
    return Path(p_str.strip())


def load_runtime_dirs():
    global RAW_DIR, TARGET_DIR
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if cfg.get("raw_dir"):
                RAW_DIR = map_container_path(cfg["raw_dir"])
            if cfg.get("target_dir"):
                TARGET_DIR = map_container_path(cfg["target_dir"])
        except Exception:
            pass
STATE_PATH = Path("/root/docker/cms/share_organizer_state.json")
LOG_PATH = Path("/root/docker/cms/logs/share_organizer.log")
LOCK_PATH = Path("/tmp/cms_share_strm_organizer.lock")

SUBTITLE_EXTS = {".ass", ".srt", ".ssa", ".sub", ".vtt"}
INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SHARE_KEY_RE = re.compile(r"/s/([A-Za-z0-9]+_[^_/?]+_[0-9]+)")
EXT_IN_URL_RE = re.compile(r"\.([A-Za-z0-9]{2,5})(?:\?|$)")


def setup_logger() -> logging.Logger:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("share_organizer")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def load_cms_credentials() -> tuple[str, str]:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    user_m = re.search(r"ADMIN_USERNAME=([^\s\"']+)", text)
    pass_m = re.search(r"ADMIN_PASSWORD=([^\s\"']+)", text)
    if not user_m or not pass_m:
        raise RuntimeError("Cannot find ADMIN_USERNAME / ADMIN_PASSWORD in compose.yml")
    return user_m.group(1), pass_m.group(1)


import subprocess

def http_json(url: str, body: dict, token: str | None = None, timeout: int = 20) -> dict:
    payload = json.dumps({"url": url, "body": body, "token": token, "timeout": timeout})
    py = (
        "import sys, json, urllib.request; "
        "p = json.load(sys.stdin); "
        "h = {'Content-Type': 'application/json'}; "
        "p.get('token') and h.update({'Authorization': 'Bearer ' + p['token']}); "
        "req = urllib.request.Request(p['url'], data=json.dumps(p['body']).encode('utf-8'), headers=h); "
        "print(urllib.request.urlopen(req, timeout=p['timeout']).read().decode('utf-8'))"
    )
    proc = subprocess.run(
        ["docker", "exec", "-i", "cms", "python3", "-c", py],
        input=payload,
        text=True,
        capture_output=True,
        check=True,
        timeout=timeout + 10,
    )
    return json.loads(proc.stdout)


def cms_login(username: str, password: str) -> str:
    res = http_json(f"{CMS_BASE_URL}/api/auth/login", {"username": username, "password": password})
    token = (res.get("data") or {}).get("token")
    if res.get("code") != 200 or not token:
        raise RuntimeError(f"CMS login failed: {res}")
    return token


def sanitize_segment(name: str) -> str:
    cleaned = INVALID_FS_CHARS.sub("_", (name or "").strip()).strip(". ")
    return cleaned or "unknown"


def extract_strm_key(content: str) -> str:
    text = content.strip()
    m = SHARE_KEY_RE.search(text)
    if m:
        return m.group(1)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def detect_video_ext(strm_content: str) -> str:
    first_line = strm_content.strip().splitlines()[0] if strm_content.strip() else ""
    base_url = first_line.split("?", 1)[0]
    m = EXT_IN_URL_RE.search(base_url)
    if m:
        return "." + m.group(1).lower()
    return ".mkv"


def build_target_index(target_dir: Path, logger: logging.Logger) -> dict[str, Path]:
    index: dict[str, Path] = {}
    if not target_dir.exists():
        return index
    for p in target_dir.rglob("*.strm"):
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            key = extract_strm_key(content)
            index.setdefault(key, p)
        except OSError as exc:
            logger.warning("Failed to read existing strm %s: %s", p, exc)
    return index


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def find_matching_subtitles(strm_path: Path) -> list[tuple[Path, str]]:
    stem = strm_path.stem
    matches: list[tuple[Path, str]] = []
    for item in strm_path.parent.iterdir():
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        if ext in SUBTITLE_EXTS and item.name.startswith(stem):
            suffix = item.name[len(stem):]
            if suffix == ext or suffix.startswith("."):
                matches.append((item, suffix))
    return matches


def resolve_target_path(rel_path: Path, strm_content: str, token: str, logger: logging.Logger) -> Path:
    video_ext = detect_video_ext(strm_content)
    virtual_path = "/" + rel_path.with_suffix(video_ext).as_posix()
    try:
        res = http_json(f"{CMS_BASE_URL}/api/media/file_recognize", {"path": virtual_path}, token=token)
    except Exception as exc:
        logger.warning("Recognize request error for %s: %s", virtual_path, exc)
        return TARGET_DIR / "未分类" / rel_path

    data = res.get("data") or {}
    if res.get("code") != 200 or not data.get("dir_name") or not data.get("name"):
        logger.warning("Recognize failed for %s: code=%s msg=%s", virtual_path, res.get("code"), res.get("msg"))
        return TARGET_DIR / "未分类" / rel_path

    media_type = data.get("type")
    top_dir = "电影" if media_type == "movie" else "电视剧"
    category = sanitize_segment(data.get("category") or "未分类")
    dir_name = sanitize_segment(data["dir_name"])
    file_name = sanitize_segment(data["name"]) + ".strm"

    if media_type == "tv" and data.get("season_name"):
        season_name = sanitize_segment(data["season_name"])
        return TARGET_DIR / top_dir / category / dir_name / season_name / file_name
    return TARGET_DIR / top_dir / category / dir_name / file_name


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"raw_to_target": {}}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    args = parser.parse_args()

    logger = setup_logger()
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.info("Another instance is running, exiting.")
        return 0

    load_runtime_dirs()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    TARGET_DIR.mkdir(parents=True, exist_ok=True)

    raw_strms = sorted(RAW_DIR.rglob("*.strm"))
    if not raw_strms:
        logger.info("No .strm files in %s", RAW_DIR)
        return 0

    state = load_state()
    raw_to_target: dict[str, str] = state.get("raw_to_target", {})
    existing_index = build_target_index(TARGET_DIR, logger)

    pending: list[tuple[Path, Path, str, str]] = []
    current_raw_rels: set[str] = set()
    for src in raw_strms:
        rel = src.relative_to(RAW_DIR)
        current_raw_rels.add(rel.as_posix())
        content = src.read_text(encoding="utf-8", errors="replace")
        key = extract_strm_key(content)
        if key in existing_index and existing_index[key].exists():
            raw_to_target.setdefault(rel.as_posix(), str(existing_index[key].relative_to(TARGET_DIR)))
            continue
        pending.append((src, rel, content, key))

    # Clean up targets whose raw source was removed (only items managed by this organizer)
    removed_count = 0
    for old_raw_rel in list(raw_to_target.keys()):
        if old_raw_rel not in current_raw_rels:
            old_target = TARGET_DIR / raw_to_target[old_raw_rel]
            if old_target.exists() and not args.dry_run:
                old_target.unlink()
                removed_count += 1
            raw_to_target.pop(old_raw_rel, None)

    if not pending:
        if not args.dry_run:
            save_state({"raw_to_target": raw_to_target})
        logger.info("Up to date. indexed=%d, removed=%d", len(existing_index), removed_count)
        return 0

    username, password = load_cms_credentials()
    token = cms_login(username, password)

    created = 0
    for src, rel, content, key in pending:
        dst = resolve_target_path(rel, content, token, logger)
        subs = find_matching_subtitles(src)
        if args.dry_run:
            logger.info("[DRY-RUN] %s -> %s (subs=%d)", rel, dst.relative_to(TARGET_DIR), len(subs))
        else:
            link_or_copy(src, dst)
            for sub_src, sub_suffix in subs:
                sub_dst = dst.with_name(dst.stem + sub_suffix)
                link_or_copy(sub_src, sub_dst)
            raw_to_target[rel.as_posix()] = str(dst.relative_to(TARGET_DIR))
            existing_index[key] = dst
            created += 1
            logger.info("Organized: %s -> %s", rel, dst.relative_to(TARGET_DIR))
        time.sleep(0.15)

    if not args.dry_run:
        save_state({"raw_to_target": raw_to_target})
    logger.info("Done. organized=%d, removed=%d, total_indexed=%d", created, removed_count, len(existing_index))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
