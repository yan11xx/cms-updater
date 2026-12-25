#!/usr/bin/env python3
"""CMS 外挂更新服务：Web 右上角按钮 + Telegram 命令菜单 + docker compose 更新。"""
import json
import os
import re
import socket
import socketserver
import ssl
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_TOKEN = os.environ.get("API_TOKEN", "cms-updater-token")
TG_PROXY = os.environ.get("TG_PROXY", "http://192.168.50.128:1071")
PORT = int(os.environ.get("PORT", "8899"))
LISTEN = os.environ.get("LISTEN", "0.0.0.0")
DB_PATH = "/root/docker/cms/config/cms-online.db"

# 与宿主机保持完全相同的绝对路径，确保 compose 中 ./config 等相对卷解析一致
# 仅服务本 CMS 实例，不涉及其他任何容器
TARGETS = {
    "cms": {"compose": "/root/docker/cms/compose.yml", "name": "cms", "title": "CMS 容器"},
}
IMAGE = "imaliang/cloud-media-sync:latest"

LOCK = threading.Lock()
STATE = {"busy": False, "current": "", "last": None, "started_at": time.time()}


def log(msg):
    print("[updater] " + str(msg), flush=True)


def run(cmd, timeout=600):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr).strip()
    except Exception as e:
        return 1, str(e)


def load_tg_config():
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("select config_json from cms_config where key='message'").fetchone()
        conn.close()
        d = json.loads(row[0])["telegram"]
        if d.get("TG_BOT_STATUS") and d.get("TG_BOT_TOKEN"):
            return d["TG_BOT_TOKEN"], str(d.get("TG_BOT_CHAT_ID", ""))
    except Exception as e:
        log("load tg config failed: %s" % e)
    return os.environ.get("TG_BOT_TOKEN", ""), os.environ.get("TG_BOT_CHAT_ID", "")


def tg_api(method, params=None, timeout=30, token=None):
    token = token or load_tg_config()[0]
    if not token:
        return None
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    data = urllib.parse.urlencode(params).encode() if params is not None else None
    req = urllib.request.Request(url, data=data)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": TG_PROXY, "http": TG_PROXY})
    )
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log("tg_api %s failed: %s" % (method, e))
        return None


def notify(text):
    _, chat = load_tg_config()
    if chat:
        tg_api(
            "sendMessage",
            {"chat_id": chat, "text": text, "disable_web_page_preview": "true"},
        )
    log("TG notify: " + text.replace("\n", " | "))


def img_version(image_id):
    rc, out = run(
        'docker image inspect %s --format \'{{index .Config.Labels "org.opencontainers.image.version"}}\''
        % image_id
    )
    return out.strip() if rc == 0 and out.strip() else "unknown"


def container_info(target):
    name = TARGETS[target]["name"]
    rc, out = run('docker inspect %s --format "{{.Image}}|{{.State.Status}}|{{.RestartCount}}"' % name)
    if rc != 0:
        return {"name": name, "version": "n/a", "status": "missing", "image_id": "", "restarts": 0}
    parts = out.strip().split("|")
    image_id = parts[0] if len(parts) > 0 else ""
    status = parts[1] if len(parts) > 1 else "unknown"
    restarts = parts[2] if len(parts) > 2 else "0"
    return {
        "name": name,
        "version": img_version(image_id),
        "status": status,
        "image_id": image_id[7:19] if image_id.startswith("sha256:") else image_id[:12],
        "restarts": int(restarts) if restarts.isdigit() else 0,
    }


def get_status(remote=False):
    info = {t: container_info(t) for t in TARGETS}
    local_id = ""
    rc, out = run('docker image inspect %s --format "{{.Id}}"' % IMAGE)
    if rc == 0:
        raw = out.strip()
        local_id = raw[7:19] if raw.startswith("sha256:") else raw[:12]
    remote_msg = ""
    if remote:
        rc, out = run("docker pull %s" % IMAGE, timeout=300)
        if rc != 0:
            remote_msg = "远程镜像检查失败"
        elif "Downloaded newer image" in out:
            remote_msg = "发现新镜像，已拉取到本地（等待更新）"
        else:
            remote_msg = "已是最新镜像"
        rc2, out2 = run('docker image inspect %s --format "{{.Id}}"' % IMAGE)
        if rc2 == 0:
            raw2 = out2.strip()
            local_id = raw2[7:19] if raw2.startswith("sha256:") else raw2[:12]
    with LOCK:
        return {
            "busy": STATE["busy"],
            "current": STATE["current"],
            "last": STATE["last"],
            "containers": info,
            "latest_local": {"version": img_version(local_id) if local_id else "unknown", "id": local_id},
            "remote_check": remote_msg,
        }


def format_version(status):
    lines = ["📦 CMS 容器版本状态"]
    for k, v in status["containers"].items():
        lines.append("• %s: %s | %s | 镜像 %s" % (k, v["version"], v["status"], v["image_id"]))
    lines.append("本地最新镜像: %s (%s)" % (status["latest_local"]["version"], status["latest_local"]["id"]))
    if status["remote_check"]:
        lines.append("远程检查: " + status["remote_check"])
    return "\n".join(lines)


def wait_running(targets, timeout=75):
    deadline = time.time() + timeout
    while time.time() < deadline:
        ok = True
        for t in targets:
            rc, out = run('docker inspect %s --format "{{.State.Status}}|{{.State.Restarting}}"' % TARGETS[t]["name"])
            if rc != 0 or not out.strip().startswith("running|false"):
                ok = False
                break
        if ok:
            return True, ""
        time.sleep(3)
    detail = []
    for t in targets:
        rc, out = run('docker logs --tail 8 %s 2>&1' % TARGETS[t]["name"])
        detail.append("%s: %s" % (t, out[-300:]))
    return False, "\n".join(detail)


def do_update(targets, source="web", claimed=False):
    msg = ""
    with LOCK:
        if STATE["busy"] and not claimed:
            return {"ok": False, "msg": "已有更新任务进行中，请稍候"}
        STATE["busy"] = True
        STATE["current"] = ", ".join(targets)
        STATE["last"] = None
    try:
        before = {t: container_info(t)["version"] for t in targets}
        notify("🔄 [%s] 开始更新容器: %s" % (source, ", ".join(targets)))
        logs = []
        for t in targets:
            cfg = TARGETS[t]
            rc, out = run("docker compose -f %s pull" % cfg["compose"], timeout=420)
            logs.append("[%s pull rc=%s] %s" % (t, rc, out[-800:]))
            if rc != 0:
                raise RuntimeError("镜像拉取失败: %s\n%s" % (t, out[-600:]))
            rc, out = run("docker compose -f %s up -d" % cfg["compose"], timeout=180)
            logs.append("[%s up rc=%s] %s" % (t, rc, out[-800:]))
            if rc != 0:
                raise RuntimeError("容器重建失败: %s\n%s" % (t, out[-600:]))
        ok, detail = wait_running(targets)
        if not ok:
            raise RuntimeError("容器未能稳定启动:\n" + detail)
        after = {t: container_info(t) for t in targets}
        lines = ["✅ 容器更新成功"]
        for t in targets:
            lines.append("• %s: %s → %s (%s)" % (t, before[t], after[t]["version"], after[t]["status"]))
        msg = "\n".join(lines)
        result = {"ok": True, "msg": msg, "detail": "\n".join(logs), "after": after}
        notify(msg)
        return result
    except Exception as e:
        msg = "❌ 容器更新失败: %s" % e
        notify(msg)
        return {"ok": False, "msg": msg, "detail": "\n".join(logs) if "logs" in locals() else ""}
    finally:
        with LOCK:
            STATE["busy"] = False
            STATE["current"] = ""
            STATE["last"] = {"ok": msg.startswith("✅"), "msg": msg, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}


def resolve_targets(arg):
    arg = (arg or "").strip().lower()
    if arg in ("", "cms"):
        return ["cms"]
    return None


def handle_command(text):
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].split("@")[0].lower()
    if cmd == "/version":
        threading.Thread(target=lambda: notify(format_version(get_status(remote=True))), daemon=True).start()
    elif cmd == "/update":
        targets = resolve_targets(parts[1] if len(parts) > 1 else "")
        if not targets:
            notify("用法: /update（仅更新当前 CMS 容器）")
            return
        threading.Thread(target=do_update, args=(targets, "TG"), daemon=True).start()


def tg_loop():
    standalone_token = os.environ.get("TG_BOT_TOKEN", "")
    commands = [
        {"command": "version", "description": "检查 CMS 容器版本"},
        {"command": "update", "description": "更新当前 CMS 容器"},
    ]
    _, chat = load_tg_config()
    tg_api("setMyCommands", {"commands": json.dumps(commands)}, token=standalone_token)
    offset = None
    last_cmd_refresh = time.time()
    while True:
        try:
            if time.time() - last_cmd_refresh > 600:
                tg_api("setMyCommands", {"commands": json.dumps(commands)}, token=standalone_token)
                last_cmd_refresh = time.time()
            params = {"timeout": 20, "allowed_updates": json.dumps(["message"])}
            if offset is not None:
                params["offset"] = offset
            res = tg_api("getUpdates", params, timeout=30, token=standalone_token)
            if res and res.get("ok"):
                for u in res.get("result", []):
                    offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    from_chat = str(msg.get("chat", {}).get("id", ""))
                    text = (msg.get("text") or "").strip()
                    if chat and from_chat != chat:
                        continue
                    if text.startswith("/"):
                        log("TG command from %s: %s" % (from_chat, text))
                        handle_command(text)
        except Exception as e:
            log("tg_loop error: %s" % e)
        time.sleep(1)



# ---------- 分享 STRM 整理插件配置与定时调度 ----------
SHARE_ORG_CONFIG_PATH = "/root/docker/cms/share_organizer_config.json"
SHARE_ORG_SCRIPT = "/root/docker/cms/share_strm_organizer.py"
SHARE_ORG_LOCK = threading.Lock()
SHARE_ORG_STATE = {"running": False}
DEFAULT_SHARE_ORG_CFG = {
    "enabled": True,
    "cron": "*/2 * * * *",
    "raw_dir": "/media/share_raw",
    "target_dir": "/media/share",
    "last_run": None,
}


def load_share_org_config():
    cfg = dict(DEFAULT_SHARE_ORG_CFG)
    try:
        if os.path.exists(SHARE_ORG_CONFIG_PATH):
            data = json.loads(open(SHARE_ORG_CONFIG_PATH, encoding="utf-8").read())
            if isinstance(data, dict):
                cfg.update(data)
    except Exception as e:
        log("load share_org config failed: %s" % e)
    return cfg


def save_share_org_config(cfg):
    with open(SHARE_ORG_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _match_cron_field(field, value, min_v, max_v, is_dow=False):
    for part in field.split(","):
        part = part.strip()
        if not part:
            return False
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                return False
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = min_v, max_v
        elif "-" in base:
            a, b = base.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                return False
            start, end = int(a), int(b)
        elif base.isdigit():
            v = int(base)
            if is_dow and v == 7:
                v = 0
            start, end = v, v
        else:
            return False
        if is_dow:
            if start == 7:
                start = 0
            if end == 7:
                end = 6
        if start < min_v or end > max_v or start > end:
            return False
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def validate_cron(expr):
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        return False, "Cron 表达式必须为 5 段: 分 时 日 月 周"
    ranges = [(0, 59, False), (0, 23, False), (1, 31, False), (1, 12, False), (0, 7, True)]
    for part, (mn, mx, dow) in zip(parts, ranges):
        matched_any = any(_match_cron_field(part, v, mn, mx, dow) for v in range(mn, (7 if dow else mx) + 1))
        if not matched_any:
            return False, "Cron 字段无效: " + part
    return True, ""


def cron_matches(expr, tm):
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        return False
    py_dow = (tm.tm_wday + 1) % 7  # 0=Sunday..6=Saturday
    vals = [tm.tm_min, tm.tm_hour, tm.tm_mday, tm.tm_mon, py_dow]
    ranges = [(0, 59, False), (0, 23, False), (1, 31, False), (1, 12, False), (0, 6, True)]
    return all(_match_cron_field(p, v, mn, mx, dow) for p, v, (mn, mx, dow) in zip(parts, vals, ranges))


def run_share_organizer(trigger="manual"):
    with SHARE_ORG_LOCK:
        if SHARE_ORG_STATE["running"]:
            return {"ok": False, "msg": "整理任务正在运行中，请稍后再试"}
        SHARE_ORG_STATE["running"] = True
    started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    try:
        rc, out = run("python3 " + SHARE_ORG_SCRIPT, timeout=300)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        summary = lines[-1] if lines else ("执行完成" if rc == 0 else "执行失败")
        ok = rc == 0
        cfg = load_share_org_config()
        cfg["last_run"] = {"time": started, "ok": ok, "trigger": trigger, "msg": summary}
        save_share_org_config(cfg)
        log("share_organizer (%s) rc=%d: %s" % (trigger, rc, summary))
        return {"ok": ok, "msg": summary, "last_run": cfg["last_run"]}
    finally:
        with SHARE_ORG_LOCK:
            SHARE_ORG_STATE["running"] = False


def share_org_scheduler_loop():
    last_minute = ""
    while True:
        try:
            now = time.localtime()
            minute_key = time.strftime("%Y-%m-%d %H:%M", now)
            if minute_key != last_minute:
                last_minute = minute_key
                cfg = load_share_org_config()
                if cfg.get("enabled") and cron_matches(cfg.get("cron", ""), now):
                    if not SHARE_ORG_STATE["running"]:
                        threading.Thread(target=run_share_organizer, args=("cron",), daemon=True).start()
        except Exception as e:
            log("share_org scheduler error: %s" % e)
        time.sleep(15)


INJECT_JS = r"""
(function () {
  var API = '/__updater/api/';
  var TOKEN = '__API_TOKEN__';
  var btn = null, panel = null, outsideHandler = null, keyHandler = null;

  function toast(msg, ok) {
    var box = document.createElement('div');
    box.style.cssText = 'position:fixed;bottom:24px;right:24px;z-index:10002;max-width:420px;padding:10px 14px;border-radius:4px;'
      + 'background:var(--color-bg-2);border:1px solid var(--color-border-2);border-left:3px solid '
      + (ok ? 'rgb(var(--success-6))' : 'rgb(var(--danger-6))')
      + ';color:var(--color-text-1);font:13px/1.5 Montserrat,sans-serif;box-shadow:0 4px 14px rgba(0,0,0,.12);white-space:pre-wrap;';
    box.textContent = msg;
    document.body.appendChild(box);
    setTimeout(function () { box.remove(); }, 5000);
  }

  function api(path, method, body) {
    return fetch(API + path, {
      method: method || 'GET',
      headers: { 'Content-Type': 'application/json', 'X-Api-Token': TOKEN },
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) { return r.json(); });
  }

  function render() {
    if (document.getElementById('__cms_updater_btn')) return;
    var host = document.querySelector('.header-right');
    if (!host) return;
    btn = document.createElement('button');
    btn.id = '__cms_updater_btn';
    btn.type = 'button';
    btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg><span>更新容器</span>';
    btn.title = '免命令行更新 CMS 容器';
    btn.style.cssText = 'font-family:Montserrat,sans-serif;font-size:12px;padding:3px 10px;border-radius:4px;'
      + 'background-color:rgba(var(--primary-6),.08);color:rgb(var(--primary-6));font-weight:500;'
      + 'height:24px;display:inline-flex;align-items:center;gap:6px;border:0;cursor:pointer;'
      + 'transition:all .3s ease;white-space:nowrap;flex-shrink:0;';
    btn.onmouseenter = function () { btn.style.backgroundColor = 'rgba(var(--primary-6),.15)'; };
    btn.onmouseleave = function () { btn.style.backgroundColor = 'rgba(var(--primary-6),.08)'; };
    btn.onclick = function (e) { e.stopPropagation(); openPanel(); };
    host.appendChild(btn);
  }

  function closePanel() {
    if (panel) { panel.remove(); panel = null; }
    if (outsideHandler) { document.removeEventListener('mousedown', outsideHandler); outsideHandler = null; }
    if (keyHandler) { document.removeEventListener('keydown', keyHandler); keyHandler = null; }
  }

  function openPanel() {
    if (panel) { closePanel(); return; }
    var rect = btn.getBoundingClientRect();
    panel = document.createElement('div');
    panel.id = '__cms_updater_panel';
    panel.style.cssText = 'position:fixed;z-index:10001;width:320px;max-width:calc(100vw - 24px);padding:14px 16px;'
      + 'border-radius:6px;background:var(--color-bg-2);color:var(--color-text-1);'
      + 'border:1px solid var(--color-border-2);box-shadow:0 4px 18px rgba(0,0,0,.14);'
      + 'font:13px/1.5 Montserrat,sans-serif;'
      + 'top:' + Math.min(rect.bottom + 8, window.innerHeight - 240) + 'px;'
      + 'right:' + Math.max(12, window.innerWidth - rect.right) + 'px;';
    panel.innerHTML = ''
      + '<div style="display:flex;align-items:center;justify-content:space-between;padding-bottom:10px;margin-bottom:12px;border-bottom:1px solid var(--color-border-2);">'
      + '<span style="font-size:14px;font-weight:600;color:var(--color-text-1);">容器更新</span>'
      + '<button id="__u_close" type="button" aria-label="关闭" style="width:22px;height:22px;display:inline-flex;align-items:center;justify-content:center;'
      + 'border:0;border-radius:4px;background:transparent;color:var(--color-text-3);font-size:16px;line-height:1;cursor:pointer;">×</button></div>'
      + '<div id="__u_info" style="font-size:12px;color:var(--color-text-2);line-height:1.9;margin-bottom:14px;">加载中...</div>'
      + '<div style="display:flex;gap:8px;">'
      + '<button id="__u_check" type="button" style="flex:1;height:28px;border-radius:4px;font-size:12px;cursor:pointer;'
      + 'background:var(--color-fill-2);border:1px solid var(--color-border-2);color:var(--color-text-1);">检查版本</button>'
      + '<button id="__u_update" type="button" style="flex:1;height:28px;border-radius:4px;font-size:12px;cursor:pointer;'
      + 'background:rgb(var(--primary-6));border:1px solid rgb(var(--primary-6));color:#fff;">更新容器</button>'
      + '</div>'
      + '<div id="__u_result" style="margin-top:10px;font-size:12px;color:var(--color-text-2);white-space:pre-wrap;"></div>';
    document.body.appendChild(panel);
    panel.querySelector('#__u_close').onclick = closePanel;
    panel.addEventListener('mousedown', function (e) { e.stopPropagation(); });
    panel.querySelector('#__u_check').onclick = function () { check(true); };
    panel.querySelector('#__u_update').onclick = function () { update('cms'); };
    outsideHandler = function (e) {
      if (panel && !panel.contains(e.target) && !btn.contains(e.target)) closePanel();
    };
    keyHandler = function (e) { if (e.key === 'Escape') closePanel(); };
    setTimeout(function () { document.addEventListener('mousedown', outsideHandler); document.addEventListener('keydown', keyHandler); }, 0);
    check(false);
  }

  function showInfo(s) {
    var el = panel && panel.querySelector('#__u_info');
    if (!el) return;
    var c = s.containers.cms || {};
    el.innerHTML = '当前版本: <b style="color:var(--color-text-1);">' + c.version + '</b> &nbsp;(' + c.status + ')<br>'
      + '本地最新: ' + s.latest_local.version
      + (s.busy ? '<br><span style="color:rgb(var(--primary-6));">更新中...</span>' : '')
      + (s.remote_check ? '<br><span style="color:rgb(var(--success-6));">' + s.remote_check + '</span>' : '');
  }

  function showResult(msg, ok, withToast) {
    var el = panel && panel.querySelector('#__u_result');
    if (el) { el.textContent = msg; el.style.color = ok ? 'rgb(var(--success-6))' : 'rgb(var(--danger-6))'; }
    if (withToast) toast(msg, ok);
  }

  function check(notify) {
    api('status?remote=1').then(function (s) {
      showInfo(s);
      if (s.remote_check) showResult(s.remote_check, true, !!notify);
    }).catch(function (e) { showResult('检查失败: ' + e, false, !!notify); });
  }

  function update(target) {
    if (!confirm('确定更新当前 CMS 容器？更新期间服务会短暂中断。')) return;
    api('update', 'POST', { target: target }).then(function (r) {
      if (!r.ok) { showResult(r.msg || '触发失败', false, true); return; }
      showResult('已开始更新，请等待...', true, false);
      var tries = 0;
      var timer = setInterval(function () {
        tries++;
        api('status').then(function (s) {
          showInfo(s);
          if (!s.busy && s.last) {
            clearInterval(timer);
            showResult(s.last.msg, s.last.ok, true);
            if (s.last.ok) setTimeout(function () { location.reload(); }, 2500);
          } else if (tries > 120) {
            clearInterval(timer);
            showResult('更新超时，请查看 Telegram 通知或容器日志', false, true);
          }
        }).catch(function () {});
      }, 2500);
    }).catch(function (e) { showResult('请求失败: ' + e, false, true); });
  }

  render();

  /* ---------- 插件扩展页注入：分享 STRM 整理 ---------- */
  var orgModalEl = null;
  var orgToastEl = null;

  function showOrgToast(msg, ok) {
    if (orgToastEl) orgToastEl.remove();
    orgToastEl = document.createElement('div');
    orgToastEl.style.cssText = 'position:fixed;top:22px;left:50%;transform:translateX(-50%);z-index:10002;background:#fff;border:1px solid ' +
      (ok ? '#b5cdff' : '#fdcdc5') + ';box-shadow:0 4px 16px rgba(0,0,0,.12);border-radius:6px;padding:10px 18px;font-size:14px;color:' +
      (ok ? '#1d2129' : '#f53f3f') + ';display:flex;align-items:center;gap:8px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;';
    orgToastEl.innerHTML = '<span style="width:8px;height:8px;border-radius:50%;background:' + (ok ? '#00b42a' : '#f53f3f') + ';display:inline-block;"></span><span></span>';
    orgToastEl.querySelector('span:last-child').textContent = msg;
    document.body.appendChild(orgToastEl);
    setTimeout(function () { if (orgToastEl) { orgToastEl.remove(); orgToastEl = null; } }, 3500);
  }

  function ensureOrgModal() {
    if (orgModalEl) return orgModalEl;
    orgModalEl = document.createElement('div');
    orgModalEl.id = '__share_org_modal';
    orgModalEl.style.cssText = 'display:none;position:fixed;inset:0;z-index:10000;background:rgba(29,33,41,.6);align-items:center;justify-content:center;padding:16px;';
    orgModalEl.innerHTML =
      '<div class="arco-modal plugin-rule-modal" style="width:600px;max-width:calc(100vw - 32px);background:#fff;border-radius:8px;box-shadow:0 8px 32px rgba(0,0,0,.18);overflow:hidden;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">' +
        '<div class="arco-modal-header" style="display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid #f2f3f5;">' +
          '<div class="arco-modal-title" style="font-size:16px;font-weight:600;color:#1d2129;">分享STRM整理配置</div>' +
          '<button type="button" id="__org_m_x" style="border:none;background:transparent;font-size:20px;line-height:1;color:#86909c;cursor:pointer;padding:2px 6px;">×</button>' +
        '</div>' +
        '<div class="arco-modal-body" style="padding:20px;font-size:13px;color:#1d2129;">' +
          '<div style="margin-bottom:16px;">' +
            '<div style="font-weight:500;margin-bottom:6px;">定时任务表达式 <span style="color:#86909c;font-weight:400;">(Cron: 分 时 日 月 周)</span></div>' +
            '<input id="__org_cron" type="text" placeholder="*/2 * * * *" style="width:100%;box-sizing:border-box;height:36px;padding:0 12px;border:1px solid #e5e6eb;border-radius:4px;background:#f7f8fa;font-size:13px;outline:none;">' +
            '<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;">' +
              '<button type="button" class="__org_preset" data-cron="*/2 * * * *" style="border:1px solid #e5e6eb;background:#fff;border-radius:4px;padding:3px 8px;font-size:12px;color:#4e5969;cursor:pointer;">每2分钟</button>' +
              '<button type="button" class="__org_preset" data-cron="*/10 * * * *" style="border:1px solid #e5e6eb;background:#fff;border-radius:4px;padding:3px 8px;font-size:12px;color:#4e5969;cursor:pointer;">每10分钟</button>' +
              '<button type="button" class="__org_preset" data-cron="0 * * * *" style="border:1px solid #e5e6eb;background:#fff;border-radius:4px;padding:3px 8px;font-size:12px;color:#4e5969;cursor:pointer;">每小时</button>' +
              '<button type="button" class="__org_preset" data-cron="0 4 * * *" style="border:1px solid #e5e6eb;background:#fff;border-radius:4px;padding:3px 8px;font-size:12px;color:#4e5969;cursor:pointer;">每天 04:00</button>' +
            '</div>' +
          '</div>' +
          '<div style="margin-bottom:16px;">' +
            '<div style="font-weight:500;margin-bottom:6px;">分享中转源目录 <span style="color:#86909c;font-weight:400;">(对应 CMS 分享同步落盘目录)</span></div>' +
            '<input id="__org_raw" type="text" style="width:100%;box-sizing:border-box;height:36px;padding:0 12px;border:1px solid #e5e6eb;border-radius:4px;background:#f7f8fa;font-size:13px;outline:none;">' +
          '</div>' +
          '<div style="margin-bottom:14px;">' +
            '<div style="font-weight:500;margin-bottom:6px;">整理目标目录 <span style="color:#86909c;font-weight:400;">(按 电影/电视剧 → 二级分类 存放)</span></div>' +
            '<input id="__org_target" type="text" style="width:100%;box-sizing:border-box;height:36px;padding:0 12px;border:1px solid #e5e6eb;border-radius:4px;background:#f7f8fa;font-size:13px;outline:none;">' +
          '</div>' +
          '<div id="__org_last" style="padding:10px 12px;border-radius:6px;background:#f7f8fa;color:#4e5969;font-size:12px;line-height:1.5;"></div>' +
        '</div>' +
        '<div class="arco-modal-footer" style="display:flex;justify-content:flex-end;gap:10px;padding:14px 20px;border-top:1px solid #f2f3f5;">' +
          '<button type="button" id="__org_m_cancel" class="arco-btn arco-btn-secondary arco-btn-shape-square arco-btn-size-medium arco-btn-status-normal">取消</button>' +
          '<button type="button" id="__org_m_save" class="arco-btn arco-btn-primary arco-btn-shape-square arco-btn-size-medium arco-btn-status-normal">保存</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(orgModalEl);

    var close = function () { orgModalEl.style.display = 'none'; };
    orgModalEl.querySelector('#__org_m_x').onclick = close;
    orgModalEl.querySelector('#__org_m_cancel').onclick = close;
    orgModalEl.addEventListener('click', function (e) { if (e.target === orgModalEl) close(); });
    orgModalEl.querySelectorAll('.__org_preset').forEach(function (b) {
      b.onclick = function () { orgModalEl.querySelector('#__org_cron').value = b.getAttribute('data-cron'); };
    });
    orgModalEl.querySelector('#__org_m_save').onclick = function () {
      var saveBtn = orgModalEl.querySelector('#__org_m_save');
      saveBtn.disabled = true;
      api('share-organizer/config', 'POST', {
        cron: orgModalEl.querySelector('#__org_cron').value.trim(),
        raw_dir: orgModalEl.querySelector('#__org_raw').value.trim(),
        target_dir: orgModalEl.querySelector('#__org_target').value.trim()
      }).then(function (r) {
        saveBtn.disabled = false;
        if (r.ok) {
          showOrgToast('保存配置成功', true);
          close();
          syncOrgCard();
        } else {
          showOrgToast(r.msg || '保存失败', false);
        }
      }).catch(function (e) {
        saveBtn.disabled = false;
        showOrgToast('保存失败: ' + e, false);
      });
    };
    return orgModalEl;
  }

  function applyCardState(card, cfg) {
    var en = !!cfg.enabled;
    card.className = 'arco-card arco-card-size-medium arco-card-bordered rule-card' + (en ? ' rule-card-active' : '');
    var badge = card.querySelector('.card-status-badge');
    var dot = card.querySelector('.status-dot');
    var txt = card.querySelector('.status-text');
    var sw = card.querySelector('.arco-switch');
    badge.className = 'card-status-badge' + (en ? '' : ' inactive');
    dot.className = 'status-dot' + (en ? ' animated' : '');
    txt.className = 'status-text' + (en ? ' active' : '');
    txt.textContent = en ? '已启用' : '未启用';
    sw.className = 'arco-switch arco-switch-type-circle' + (en ? ' arco-switch-checked' : '');
    sw.setAttribute('aria-checked', en ? 'true' : 'false');
    card._orgCfg = cfg;
  }

  function syncOrgCard() {
    var card = document.getElementById('__share_org_card');
    if (!card) return;
    api('share-organizer/config').then(function (r) {
      if (r && r.ok && r.data) applyCardState(card, r.data);
    }).catch(function () {});
  }

  function mountShareOrgCard() {
    if (location.pathname !== '/plugin') return;
    var grid = document.querySelector('.rule-container');
    if (!grid || document.getElementById('__share_org_card')) return;

    var card = document.createElement('div');
    card.id = '__share_org_card';
    card.className = 'arco-card arco-card-size-medium arco-card-bordered rule-card';
    card.innerHTML =
      '<div class="arco-card-body">' +
        '<div class="card-status-badge inactive"><span class="status-dot"></span></div>' +
        '<div class="rule-header">' +
          '<div class="rule-title">分享STRM整理</div>' +
          '<div class="rule-status">' +
            '<span class="status-text">未启用</span>' +
            '<button type="button" role="switch" aria-checked="false" class="arco-switch arco-switch-type-circle"><span class="arco-switch-handle"><span class="arco-switch-handle-icon"></span></span></button>' +
          '</div>' +
        '</div>' +
        '<div class="rule-content"><p>按CMS规则自动重命名分享STRM并按二级分类存放，不动源分享目录</p></div>' +
        '<div class="rule-footer"><div class="button-group">' +
          '<button type="button" class="arco-btn arco-btn-secondary arco-btn-shape-square arco-btn-size-medium arco-btn-status-normal action-button config-button">' +
            '<svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="4" class="arco-icon"><path d="M24 31a7 7 0 1 0 0-14 7 7 0 0 0 0 14Z"/><path d="m39.8 27.6 3.2-2.2v-2.8l-3.2-2.2a16 16 0 0 0-1.1-2.8l1.2-3.7-2-2-3.7 1.2a16 16 0 0 0-2.8-1.1L29.4 7h-2.8l-2.2 3.2a16 16 0 0 0-2.8 1.1l-3.7-1.2-2 2 1.2 3.7a16 16 0 0 0-1.1 2.8L12.8 22.6v2.8l3.2 2.2c.3 1 .7 1.9 1.1 2.8l-1.2 3.7 2 2 3.7-1.2c.9.4 1.8.8 2.8 1.1l2.2 3.2h2.8l2.2-3.2c1-.3 1.9-.7 2.8-1.1l3.7 1.2 2-2-1.2-3.7c.4-.9.8-1.8 1.1-2.8Z"/></svg>' +
            '<span>配置规则</span>' +
          '</button>' +
          '<button type="button" class="arco-btn arco-btn-secondary arco-btn-shape-square arco-btn-size-medium arco-btn-status-normal action-button run-button">' +
            '<svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="4" class="arco-icon"><path d="M12.533 7.965A1 1 0 0 0 11 8.81v30.377a1 1 0 0 0 1.533.846L36.656 24.84a1 1 0 0 0 0-1.692L12.533 7.965Z"/></svg>' +
            '<span>立即运行</span>' +
          '</button>' +
        '</div></div>' +
      '</div>';

    grid.appendChild(card);

    var sw = card.querySelector('.arco-switch');
    sw.onclick = function () {
      var next = !(card._orgCfg && card._orgCfg.enabled);
      api('share-organizer/config', 'POST', { enabled: next }).then(function (r) {
        if (r.ok && r.data) {
          applyCardState(card, r.data);
          showOrgToast(next ? '启用成功' : '禁用成功', true);
        } else {
          showOrgToast((r && r.msg) || '操作失败', false);
        }
      }).catch(function () { showOrgToast('更新状态失败', false); });
    };

    card.querySelector('.config-button').onclick = function () {
      var m = ensureOrgModal();
      api('share-organizer/config').then(function (r) {
        if (r && r.ok && r.data) {
          var d = r.data;
          m.querySelector('#__org_cron').value = d.cron || '*/2 * * * *';
          m.querySelector('#__org_raw').value = d.raw_dir || '/media/share_raw';
          m.querySelector('#__org_target').value = d.target_dir || '/media/share';
          var lr = d.last_run;
          m.querySelector('#__org_last').textContent = lr
            ? ('最近运行：' + lr.time + ' (' + lr.trigger + ') — ' + (lr.ok ? '成功' : '失败') + '：' + lr.msg)
            : '最近运行：暂无记录';
        }
        m.style.display = 'flex';
      }).catch(function () {
        showOrgToast('获取规则配置失败', false);
      });
    };

    var runBtn = card.querySelector('.run-button');
    runBtn.onclick = function () {
      if (!confirm('确定要立即执行分享STRM整理吗？')) return;
      runBtn.disabled = true;
      runBtn.querySelector('span').textContent = '运行中...';
      api('share-organizer/run', 'POST', {}).then(function (r) {
        runBtn.disabled = false;
        runBtn.querySelector('span').textContent = '立即运行';
        showOrgToast((r && r.msg) || (r.ok ? '执行成功' : '执行失败'), !!(r && r.ok));
        syncOrgCard();
      }).catch(function () {
        runBtn.disabled = false;
        runBtn.querySelector('span').textContent = '立即运行';
        showOrgToast('执行失败，请检查网络连接', false);
      });
    };

    syncOrgCard();
  }

  mountShareOrgCard();
  setInterval(mountShareOrgCard, 600);

  var tries = 0;
  var watch = setInterval(function () {
    tries++;
    if (document.getElementById('__cms_updater_btn') || tries > 40) { clearInterval(watch); return; }
    render();
  }, 250);
})();
""".replace("__API_TOKEN__", API_TOKEN)


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _js(self, body):
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        token = self.headers.get("X-Api-Token", "")
        return token == API_TOKEN

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if path == "/inject.js":
            return self._js(INJECT_JS)
        if path == "/api/status":
            return self._json(get_status(remote=(qs.get("remote", ["0"])[0] == "1")))
        if path == "/api/share-organizer/config":
            cfg = load_share_org_config()
            cfg["running"] = SHARE_ORG_STATE["running"]
            return self._json({"ok": True, "data": cfg})
        if path == "/api/health":
            return self._json({"ok": True})
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/api/update", "/api/share-organizer/config", "/api/share-organizer/run"):
            return self._json({"error": "not found"}, 404)
        if not self._authed():
            return self._json({"ok": False, "msg": "未授权"}, 401)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            body = {}
        if path == "/api/share-organizer/config":
            cfg = load_share_org_config()
            if "cron" in body:
                ok, err = validate_cron(body["cron"])
                if not ok:
                    return self._json({"ok": False, "msg": err}, 400)
                cfg["cron"] = body["cron"].strip()
            if "enabled" in body:
                cfg["enabled"] = bool(body["enabled"])
            if body.get("raw_dir"):
                cfg["raw_dir"] = str(body["raw_dir"]).strip()
            if body.get("target_dir"):
                cfg["target_dir"] = str(body["target_dir"]).strip()
            save_share_org_config(cfg)
            cfg["running"] = SHARE_ORG_STATE["running"]
            return self._json({"ok": True, "msg": "保存成功", "data": cfg})
        if path == "/api/share-organizer/run":
            res = run_share_organizer("manual")
            return self._json(res)
        targets = resolve_targets(body.get("target", "cms"))
        if not targets:
            return self._json({"ok": False, "msg": "无效目标"}, 400)
        with LOCK:
            if STATE["busy"]:
                return self._json({"ok": False, "msg": "已有更新任务进行中"})
            STATE["busy"] = True
            STATE["current"] = ", ".join(targets)
        threading.Thread(target=do_update, args=(targets, "Web", True), daemon=True).start()
        return self._json({"ok": True, "msg": "已开始更新: " + ", ".join(targets)})


# ---------- Telegram API 透明中转：把 /version /update 交给外挂，其余透传 CMS ----------
OUR_COMMANDS = [
    {"command": "version", "description": "检查当前 CMS 容器版本"},
    {"command": "update", "description": "更新当前 CMS 容器"},
]
GET_UPDATES_LOCK = threading.Lock()
OFFSET_FILE = "/root/docker/cms-updater/tg_offset.txt"
SEEN_UIDS = set()
LAST_CMD = {"text": None, "ts": 0.0}


def load_forced_offset():
    try:
        return int(open(OFFSET_FILE).read().strip() or 0)
    except Exception:
        return 0


FORCED_OFFSET = load_forced_offset()
log("forced TG offset = %d" % FORCED_OFFSET)


def advance_forced_offset(uid):
    global FORCED_OFFSET
    uid = int(uid or 0)
    if uid + 1 > FORCED_OFFSET:
        FORCED_OFFSET = uid + 1
        try:
            with open(OFFSET_FILE, "w") as f:
                f.write(str(FORCED_OFFSET))
            log("forced TG offset -> %d" % FORCED_OFFSET)
        except Exception as e:
            log("save forced offset failed: %s" % e)


def merge_our_commands(cmds):
    ours = {c["command"] for c in OUR_COMMANDS}
    kept = [c for c in cmds if c.get("command") not in ours]
    return kept + [dict(c) for c in OUR_COMMANDS]


def forward_tg(method, path, body, content_type):
    _q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    _safe = {k: v for k, v in _q.items() if k != "commands"}
    log("TG proxy %s /%s q=%s" % (method, path.split("?")[0].split("/")[-1], _safe))
    is_get_updates = "/getUpdates" in path
    is_set_commands = "/setMyCommands" in path
    if is_set_commands:
        parsed = urllib.parse.urlparse(path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "commands" in qs:
            try:
                cmds = merge_our_commands(json.loads(qs["commands"][0]))
                qs["commands"] = [json.dumps(cmds, ensure_ascii=False)]
                path = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(qs, doseq=True)))
                log("setMyCommands merged with %s" % [c["command"] for c in OUR_COMMANDS])
            except Exception as e:
                log("setMyCommands query augment failed: %s" % e)
    if is_set_commands and body:
        try:
            if "application/json" in (content_type or ""):
                payload = json.loads(body.decode("utf-8"))
                payload["commands"] = merge_our_commands(payload.get("commands", []))
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                payload = urllib.parse.parse_qs(body.decode("utf-8"))
                cmds = merge_our_commands(json.loads(payload.get("commands", ["[]"])[0]))
                payload["commands"] = [json.dumps(cmds, ensure_ascii=False)]
                body = urllib.parse.urlencode(payload, doseq=True).encode("utf-8")
        except Exception as e:
            log("setMyCommands augment failed: %s" % e)

    if is_get_updates:
        parsed = urllib.parse.urlparse(path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        orig = int(qs.get("offset", ["0"])[0] or 0)
        eff = max(orig, FORCED_OFFSET)
        if eff > orig:
            qs["offset"] = [str(eff)]
            path = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(qs, doseq=True)))
            log("getUpdates offset forced %d -> %d" % (orig, eff))

    req = urllib.request.Request(
        "https://api.telegram.org" + path,
        data=body if body else None,
        method=method,
    )
    if body:
        req.add_header("Content-Type", content_type or "application/x-www-form-urlencoded")
    req.add_header("Accept-Encoding", "identity")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": TG_PROXY, "http": TG_PROXY})
    )
    if is_get_updates:
        with GET_UPDATES_LOCK:
            with opener.open(req, timeout=40) as r:
                status = r.status
                resp = r.read()
    else:
        with opener.open(req, timeout=40) as r:
            status = r.status
            resp = r.read()
    ctype = "application/json; charset=utf-8"

    if is_get_updates and status == 200:
        try:
            data = json.loads(resp.decode("utf-8"))
            _, chat = load_tg_config()
            kept, intercepted = [], []
            max_uid = 0
            for u in data.get("result", []):
                uid = int(u.get("update_id", 0) or 0)
                max_uid = max(max_uid, uid)
                msg = u.get("message") or {}
                text = (msg.get("text") or "").strip()
                first = text.split()[0].split("@")[0].lower() if text else ""
                if first in ("/version", "/update") and (not chat or str(msg.get("chat", {}).get("id", "")) == chat):
                    now = time.time()
                    if uid in SEEN_UIDS or (text == LAST_CMD["text"] and now - LAST_CMD["ts"] < 3):
                        log("duplicate/rate-limited TG command ignored: uid=%d %s" % (uid, text))
                    else:
                        LAST_CMD["text"] = text
                        LAST_CMD["ts"] = now
                        SEEN_UIDS.add(uid)
                        if len(SEEN_UIDS) > 2000:
                            SEEN_UIDS.clear()
                        intercepted.append(text)
                        log("intercepted TG command: %s (uid=%d)" % (text, uid))
                else:
                    kept.append(u)
            data["result"] = kept
            resp = json.dumps(data, ensure_ascii=False).encode("utf-8")
            if max_uid:
                advance_forced_offset(max_uid)
            for cmd in intercepted:
                threading.Thread(target=handle_command, args=(cmd,), daemon=True).start()
        except Exception as e:
            log("getUpdates filter failed: %s" % e)
    return status, resp, ctype


class TGProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = self.request.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, rest = data.split(b"\r\n\r\n", 1)
            lines = head.decode("latin1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2:
                return
            method, path = parts[0], parts[1]
            hdrs = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            if "chunked" in hdrs.get("transfer-encoding", "").lower():
                body = b""
                buf = rest
                while True:
                    while b"\r\n" not in buf:
                        chunk = self.request.recv(65536)
                        if not chunk:
                            return
                        buf += chunk
                    line, buf = buf.split(b"\r\n", 1)
                    size = int(line.split(b";")[0].strip(), 16)
                    if size == 0:
                        break
                    while len(buf) < size + 2:
                        chunk = self.request.recv(65536)
                        if not chunk:
                            return
                        buf += chunk
                    body += buf[:size]
                    buf = buf[size + 2:]
            else:
                length = int(hdrs.get("content-length", "0") or 0)
                body = rest
                while len(body) < length:
                    chunk = self.request.recv(65536)
                    if not chunk:
                        break
                    body += chunk
                body = body[:length]
            status, resp, ctype = forward_tg(method, path, body, hdrs.get("content-type", ""))
            header = (
                "HTTP/1.1 %d OK\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % (status, ctype, len(resp))
            )
            self.request.sendall(header.encode("latin1") + resp)
        except Exception as e:
            log("proxy handler error: %s" % e)
            try:
                self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception:
                pass


class TGProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    ssl_ctx = None

    def get_request(self):
        sock, addr = super().get_request()
        return self.ssl_ctx.wrap_socket(sock, server_side=True), addr


def start_tg_proxy():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/certs/server.crt", "/certs/server.key")
    TGProxyServer.ssl_ctx = ctx
    srv = TGProxyServer(("0.0.0.0", 443), TGProxyHandler)
    log("TG API TLS proxy listening on 443")
    srv.serve_forever()


REAL_PROXY_HOST = "192.168.50.128"
REAL_PROXY_PORT = 1071


def pipe_sock(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except Exception:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except Exception:
            pass


class ConnectProxyHandler(socketserver.BaseRequestHandler):
    """HTTP CONNECT 分流：TG 走本地 TLS 中转，其余透传原代理。"""

    def handle(self):
        up = None
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                c = self.request.recv(4096)
                if not c:
                    return
                data += c
            head, rest = data.split(b"\r\n\r\n", 1)
            first = head.split(b"\r\n")[0].decode("latin1")
            parts = first.split()
            if len(parts) < 3 or parts[0].upper() != "CONNECT":
                self.request.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                return
            target = parts[1]
            host, _, port = target.rpartition(":")
            port = int(port or 443)
            if host.lower() == "api.telegram.org" and port == 443:
                up = socket.create_connection(("127.0.0.1", 443), timeout=15)
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                up = socket.create_connection((REAL_PROXY_HOST, REAL_PROXY_PORT), timeout=15)
                up.sendall(head + b"\r\n\r\n" + rest)
                resp = b""
                while b"\r\n\r\n" not in resp:
                    c = up.recv(4096)
                    if not c:
                        return
                    resp += c
                self.request.sendall(resp)
                if b" 200 " not in resp.split(b"\r\n")[0]:
                    return
            t1 = threading.Thread(target=pipe_sock, args=(self.request, up), daemon=True)
            t2 = threading.Thread(target=pipe_sock, args=(up, self.request), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except Exception as e:
            log("connect proxy error: %s" % e)
        finally:
            try:
                self.request.close()
            except Exception:
                pass
            if up:
                try:
                    up.close()
                except Exception:
                    pass


def start_connect_proxy():
    srv = socketserver.ThreadingTCPServer(("0.0.0.0", 8080), ConnectProxyHandler)
    srv.allow_reuse_address = True
    srv.daemon_threads = True
    log("CMS_PROXY CONNECT router listening on 8080")
    srv.serve_forever()


def main():
    log("starting, listen=%s:%s targets=%s" % (LISTEN, PORT, list(TARGETS)))
    if os.environ.get("TG_PROXY_TLS") == "1":
        threading.Thread(target=start_tg_proxy, daemon=True).start()
        threading.Thread(target=start_connect_proxy, daemon=True).start()
    # 仅当配置了独立更新 Bot token 时启用命令轮询；
    # CMS 通知机器人 token 由 CMS 后端独占 getUpdates，避免 409 冲突，仅复用其 sendMessage 发通知。
    if os.environ.get("TG_BOT_TOKEN"):
        threading.Thread(target=tg_loop, daemon=True).start()
    else:
        log("no standalone TG_BOT_TOKEN; command polling disabled, notifications still use CMS bot")
    threading.Thread(target=share_org_scheduler_loop, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN, PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
