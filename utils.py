import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


HOST = "127.0.0.1"
PORT = 8930
CACHE_ROOT = "cache"
UI_TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "web_ui.html")

PROXY_OPENER = None
PROXY_MODE = "system"
PROXY_CUSTOM_URL = ""
CURRENT_PROXY_DISPLAY = "direct"
SYSTEM_PROXY_DISPLAY = "direct"

AUTO_EXIT_ENABLED = True
AUTO_EXIT_GRACE_SECONDS = 3
CLIENT_HEARTBEAT_TIMEOUT_SECONDS = 6

ACTIVE_BROWSER_CLIENTS = {}
ACTIVE_BROWSER_CLIENTS_SEEN = False
NO_BROWSER_CLIENTS_SINCE = None
CLIENTS_LOCK = threading.Lock()

GLOBAL_LOCK = threading.Lock()
HLS_SESSIONS = {}
MP4_OBJECTS = {}

LOCAL_BYPASS_HOSTS = {"127.0.0.1", "localhost", "::1"}


def should_bypass_proxy(host):
    if not host:
        return False

    host_name = urllib.parse.urlsplit(f"//{host}").hostname or host
    host_name = host_name.strip().lower()
    if host_name in LOCAL_BYPASS_HOSTS:
        return True

    env_proxies = urllib.request.getproxies_environment()
    if env_proxies and urllib.request.proxy_bypass_environment(host, env_proxies):
        return True

    proxy_bypass_registry = getattr(urllib.request, "proxy_bypass_registry", None)
    if proxy_bypass_registry is None:
        return False

    try:
        return bool(proxy_bypass_registry(host))
    except Exception:
        return False


class SmartProxyHandler(urllib.request.ProxyHandler):
    def proxy_open(self, req, proxy, proxy_type):
        orig_type = req.type
        proxy_type, user, password, hostport = urllib.request._parse_proxy(proxy)
        if proxy_type is None:
            proxy_type = orig_type

        if req.host and should_bypass_proxy(req.host):
            return None

        if user and password:
            user_pass = "%s:%s" % (
                urllib.parse.unquote(user),
                urllib.parse.unquote(password),
            )
            creds = base64.b64encode(user_pass.encode()).decode("ascii")
            req.add_header("Proxy-authorization", "Basic " + creds)

        hostport = urllib.parse.unquote(hostport)
        req.set_proxy(hostport, proxy_type)
        if orig_type == proxy_type or orig_type == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def detect_proxies():
    proxies = {}

    getproxies_registry = getattr(urllib.request, "getproxies_registry", None)
    if getproxies_registry is not None:
        try:
            proxies.update(getproxies_registry())
        except Exception:
            pass

    for scheme, proxy in urllib.request.getproxies_environment().items():
        if scheme == "no":
            continue
        proxies[scheme] = proxy

    return proxies


def summarize_proxy(proxies):
    if not proxies:
        return "direct"

    for key in ("https", "http", "all", "ftp", "socks"):
        value = proxies.get(key)
        if value:
            return value

    for value in proxies.values():
        if value:
            return value

    return "direct"


def normalize_proxy_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    return url


def build_effective_proxies():
    global CURRENT_PROXY_DISPLAY
    global SYSTEM_PROXY_DISPLAY

    system_proxies = detect_proxies()
    SYSTEM_PROXY_DISPLAY = summarize_proxy(system_proxies)

    if PROXY_MODE == "direct":
        CURRENT_PROXY_DISPLAY = "direct"
        return {}

    if PROXY_MODE == "custom":
        proxy_url = normalize_proxy_url(PROXY_CUSTOM_URL)
        CURRENT_PROXY_DISPLAY = proxy_url or "direct"
        if not proxy_url:
            return {}
        return {
            "http": proxy_url,
            "https": proxy_url,
            "ftp": proxy_url,
        }

    CURRENT_PROXY_DISPLAY = SYSTEM_PROXY_DISPLAY
    return system_proxies


def setup_proxy_opener():
    global PROXY_OPENER

    proxies = build_effective_proxies()
    PROXY_OPENER = urllib.request.build_opener(SmartProxyHandler(proxies))
    return proxies


def open_url(req, timeout=60):
    global PROXY_OPENER

    if PROXY_OPENER is None:
        setup_proxy_opener()

    return PROXY_OPENER.open(req, timeout=timeout)


def safe_mkdir(path):
    os.makedirs(path, exist_ok=True)


def ensure_cache_dirs():
    safe_mkdir(CACHE_ROOT)
    safe_mkdir(os.path.join(CACHE_ROOT, "hls"))
    safe_mkdir(os.path.join(CACHE_ROOT, "mp4"))


def move_dir_contents(src_dir, dst_dir):
    if not os.path.isdir(src_dir):
        return

    safe_mkdir(dst_dir)
    for name in os.listdir(src_dir):
        src_path = os.path.join(src_dir, name)
        dst_path = os.path.join(dst_dir, name)
        if os.path.exists(dst_path):
            continue
        shutil.move(src_path, dst_path)

    try:
        if not os.listdir(src_dir):
            os.rmdir(src_dir)
    except OSError:
        pass


def migrate_legacy_cache_layout():
    ensure_cache_dirs()

    legacy_video_root = "video_cache"
    if os.path.isdir(legacy_video_root) and os.path.abspath(legacy_video_root) != os.path.abspath(CACHE_ROOT):
        move_dir_contents(os.path.join(legacy_video_root, "hls"), os.path.join(CACHE_ROOT, "hls"))
        move_dir_contents(os.path.join(legacy_video_root, "mp4"), os.path.join(CACHE_ROOT, "mp4"))
        try:
            if not os.listdir(legacy_video_root):
                os.rmdir(legacy_video_root)
        except OSError:
            pass

    legacy_hls_root = "hls_cache"
    if os.path.isdir(legacy_hls_root):
        move_dir_contents(legacy_hls_root, os.path.join(CACHE_ROOT, "hls"))


def reset_cache_root():
    if os.path.isdir(CACHE_ROOT):
        shutil.rmtree(CACHE_ROOT, ignore_errors=True)
    ensure_cache_dirs()


def clear_all_cache():
    global HLS_SESSIONS
    global MP4_OBJECTS

    with GLOBAL_LOCK:
        for session in HLS_SESSIONS.values():
            try:
                session.executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        for obj in MP4_OBJECTS.values():
            try:
                obj.executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        HLS_SESSIONS = {}
        MP4_OBJECTS = {}

    reset_cache_root()


def register_browser_client(client_id):
    global ACTIVE_BROWSER_CLIENTS_SEEN
    global NO_BROWSER_CLIENTS_SINCE

    if not client_id:
        return

    with CLIENTS_LOCK:
        ACTIVE_BROWSER_CLIENTS[client_id] = time.time()
        ACTIVE_BROWSER_CLIENTS_SEEN = True
        NO_BROWSER_CLIENTS_SINCE = None


def touch_browser_client(client_id):
    if not client_id:
        return

    with CLIENTS_LOCK:
        if client_id in ACTIVE_BROWSER_CLIENTS:
            ACTIVE_BROWSER_CLIENTS[client_id] = time.time()


def unregister_browser_client(client_id):
    global NO_BROWSER_CLIENTS_SINCE

    if not client_id:
        return

    with CLIENTS_LOCK:
        ACTIVE_BROWSER_CLIENTS.pop(client_id, None)
        if ACTIVE_BROWSER_CLIENTS_SEEN and not ACTIVE_BROWSER_CLIENTS:
            NO_BROWSER_CLIENTS_SINCE = time.time()


def prune_stale_browser_clients():
    global NO_BROWSER_CLIENTS_SINCE

    now = time.time()
    with CLIENTS_LOCK:
        stale_ids = [
            client_id
            for client_id, ts in ACTIVE_BROWSER_CLIENTS.items()
            if now - ts > CLIENT_HEARTBEAT_TIMEOUT_SECONDS
        ]
        for client_id in stale_ids:
            ACTIVE_BROWSER_CLIENTS.pop(client_id, None)
        if ACTIVE_BROWSER_CLIENTS_SEEN and not ACTIVE_BROWSER_CLIENTS and NO_BROWSER_CLIENTS_SINCE is None:
            NO_BROWSER_CLIENTS_SINCE = now


def should_auto_exit_server():
    if not AUTO_EXIT_ENABLED:
        return False

    prune_stale_browser_clients()
    with CLIENTS_LOCK:
        if not ACTIVE_BROWSER_CLIENTS_SEEN:
            return False
        if ACTIVE_BROWSER_CLIENTS:
            return False
        if NO_BROWSER_CLIENTS_SINCE is None:
            return False
        return (time.time() - NO_BROWSER_CLIENTS_SINCE) >= AUTO_EXIT_GRACE_SECONDS


def auto_exit_monitor(server):
    while True:
        time.sleep(2)
        if should_auto_exit_server():
            print("No browser clients remain, stopping server.")
            try:
                server.shutdown()
            except Exception:
                pass
            return


def get_proxy_config_payload():
    mode_label_map = {
        "system": f"系统代理: {SYSTEM_PROXY_DISPLAY}",
        "direct": "直连: 不走代理",
        "custom": "自定义代理",
    }
    return {
        "ok": True,
        "mode": PROXY_MODE,
        "custom_url": PROXY_CUSTOM_URL,
        "current_proxy": CURRENT_PROXY_DISPLAY,
        "system_proxy": SYSTEM_PROXY_DISPLAY,
        "mode_label": mode_label_map.get(PROXY_MODE, "当前使用的代理"),
        "auto_exit_enabled": AUTO_EXIT_ENABLED,
    }


def load_index_html_template():
    with open(UI_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return f.read()


def sha1_text(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def parse_int(value, default, min_value=None, max_value=None):
    try:
        n = int(value)
    except Exception:
        n = default
    if min_value is not None:
        n = max(min_value, n)
    if max_value is not None:
        n = min(max_value, n)
    return n


def guess_mime(url):
    lower = urllib.parse.urlparse(url).path.lower()
    if lower.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    if lower.endswith(".ts"):
        return "video/mp2t"
    if lower.endswith(".m4s"):
        return "video/iso.segment"
    if lower.endswith(".mp4"):
        return "video/mp4"
    if lower.endswith(".aac"):
        return "audio/aac"
    if lower.endswith(".mp3"):
        return "audio/mpeg"
    if lower.endswith(".vtt"):
        return "text/vtt"
    return "application/octet-stream"


def make_headers(referer="", extra=None):
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "*/*",
    }
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    return headers


def fetch_bytes(url, referer="", timeout=60, extra_headers=None):
    req = urllib.request.Request(
        url,
        headers=make_headers(referer, extra_headers),
    )

    try:
        with open_url(req, timeout=timeout) as resp:
            status = getattr(resp, "status", resp.getcode())

            if status >= 400:
                raise RuntimeError(f"HTTP {status}")

            data = resp.read()
            ctype = resp.headers.get("Content-Type", guess_mime(url))
            return data, ctype, resp.headers, status

    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from e


def fetch_text(url, referer="", timeout=30):
    data, _, headers, _ = fetch_bytes(url, referer=referer, timeout=timeout)
    charset = "utf-8"
    ctype = headers.get("Content-Type", "")
    m = re.search(r"charset=([^\s;]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    return data.decode(charset, errors="replace"), headers


def cache_size_of_dir(path):
    total = 0
    if not os.path.isdir(path):
        return 0
    for name in os.listdir(path):
        p = os.path.join(path, name)
        if os.path.isfile(p):
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
    return total


def parse_content_range(value):
    if not value:
        return None
    m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", value)
    if not m:
        return None
    total = None if m.group(3) == "*" else int(m.group(3))
    return int(m.group(1)), int(m.group(2)), total


def parse_range_header(range_header, total_size):
    if not range_header:
        return 0, total_size - 1, False

    m = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not m:
        return None, None, False

    a, b = m.group(1), m.group(2)

    if a == "" and b == "":
        return None, None, False

    if a == "":
        suffix = int(b)
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(a)
        end = int(b) if b else total_size - 1

    if start < 0 or start >= total_size or end < start:
        return None, None, True

    return start, min(end, total_size - 1), True
