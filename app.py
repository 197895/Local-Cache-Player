import json
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import utils
from hls_session import get_hls_session, rewrite_playlist
from mp4_session import get_mp4_object


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    def is_client_disconnect(self, exc):
        return isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError))

    def send_bytes(self, status, data, content_type="application/octet-stream", cache_control="no-store"):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            if self.is_client_disconnect(e):
                return
            raise

    def send_text(self, status, text, content_type="text/plain; charset=utf-8"):
        self.send_bytes(status, text.encode("utf-8"), content_type=content_type)

    def send_json(self, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_bytes(200, data, content_type="application/json; charset=utf-8")

    def read_json_body(self):
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = max(0, int(raw_len))
        except Exception:
            content_length = 0
        raw = self.rfile.read(content_length) if content_length > 0 else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def parse_query(self):
        parsed = utils.urllib.parse.urlparse(self.path)
        return parsed.path, utils.urllib.parse.parse_qs(parsed.query)

    def render_index_html(self):
        return utils.load_index_html_template().replace("__CURRENT_PROXY__", utils.CURRENT_PROXY_DISPLAY)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_POST(self):
        path, _ = self.parse_query()

        if path == "/cache/clear":
            return self.handle_clear_cache()
        if path == "/proxy/config":
            return self.handle_set_proxy_config()
        if path == "/client/open":
            return self.handle_client_open()
        if path == "/client/ping":
            return self.handle_client_ping()
        if path == "/client/close":
            return self.handle_client_close()

        self.send_error(404, "Not found")

    def do_GET(self):
        path, qs = self.parse_query()

        if path == "/":
            return self.send_text(200, self.render_index_html(), "text/html; charset=utf-8")
        if path == "/status":
            return self.handle_status()
        if path == "/proxy/config":
            return self.handle_get_proxy_config()
        if path == "/hls/playlist":
            return self.handle_hls_playlist(qs)
        if path == "/hls/segment":
            return self.handle_hls_segment(qs)
        if path == "/hls/resource":
            return self.handle_hls_resource(qs)
        if path == "/mp4/video":
            return self.handle_mp4_video(qs)

        self.send_error(404, "Not found")

    def handle_status(self):
        with utils.GLOBAL_LOCK:
            items = [s.status() for s in utils.HLS_SESSIONS.values()] + [m.status() for m in utils.MP4_OBJECTS.values()]
        items.sort(key=lambda x: x.get("last_access", 0), reverse=True)
        return self.send_json(items[:12])

    def handle_clear_cache(self):
        utils.clear_all_cache()
        return self.send_json({"ok": True, "message": "cache cleared"})

    def handle_get_proxy_config(self):
        utils.setup_proxy_opener()
        return self.send_json(utils.get_proxy_config_payload())

    def handle_set_proxy_config(self):
        try:
            payload = self.read_json_body()
        except Exception as e:
            return self.send_json({"ok": False, "error": f"invalid json: {e}"})

        mode = str(payload.get("mode", "system")).strip().lower()
        custom_url = utils.normalize_proxy_url(payload.get("custom_url", ""))

        if mode not in {"system", "direct", "custom"}:
            return self.send_json({"ok": False, "error": "invalid proxy mode"})
        if mode == "custom" and not custom_url:
            return self.send_json({"ok": False, "error": "custom proxy url is required"})

        utils.PROXY_MODE = mode
        utils.PROXY_CUSTOM_URL = custom_url
        utils.AUTO_EXIT_ENABLED = bool(payload.get("auto_exit_enabled", True))
        utils.PROXY_OPENER = None
        utils.setup_proxy_opener()

        return self.send_json(utils.get_proxy_config_payload())

    def handle_client_open(self):
        try:
            payload = self.read_json_body()
        except Exception:
            payload = {}
        utils.register_browser_client(str(payload.get("client_id", "")).strip())
        return self.send_json({"ok": True})

    def handle_client_ping(self):
        try:
            payload = self.read_json_body()
        except Exception:
            payload = {}
        utils.touch_browser_client(str(payload.get("client_id", "")).strip())
        return self.send_json({"ok": True})

    def handle_client_close(self):
        try:
            payload = self.read_json_body()
        except Exception:
            payload = {}
        utils.unregister_browser_client(str(payload.get("client_id", "")).strip())
        return self.send_json({"ok": True})

    def handle_hls_playlist(self, qs):
        url = qs.get("url", [""])[0]
        referer = qs.get("referer", [""])[0]
        cache_mb = utils.parse_int(qs.get("cache_mb", ["1024"])[0], 1024, 64, 16384)
        prefetch_frags = utils.parse_int(qs.get("prefetch_frags", ["80"])[0], 80, 0, 1000)
        concurrency = utils.parse_int(qs.get("concurrency", ["6"])[0], 6, 1, 32)

        if not url:
            return self.send_error(400, "missing url")

        session = get_hls_session(url, cache_mb, prefetch_frags, concurrency, referer)

        try:
            text, _ = utils.fetch_text(url, referer=referer, timeout=30)
            out = rewrite_playlist(text, url, session, cache_mb, prefetch_frags, concurrency, referer)
        except Exception as e:
            return self.send_error(502, f"failed to fetch playlist: {e}")

        return self.send_text(200, out, "application/vnd.apple.mpegurl; charset=utf-8")

    def handle_hls_segment(self, qs):
        sid = qs.get("sid", [""])[0]
        idx = utils.parse_int(qs.get("i", ["-1"])[0], -1)

        with utils.GLOBAL_LOCK:
            session = utils.HLS_SESSIONS.get(sid)

        if session is None:
            return self.send_error(404, "session not found")

        with session.lock:
            if idx < 0 or idx >= len(session.segments):
                return self.send_error(404, "segment index out of range")
            url = session.segments[idx]

        session.schedule_prefetch_from(idx + 1)

        try:
            data = session.get_resource(url)
        except Exception as e:
            return self.send_error(502, f"failed to fetch segment: {e}")

        return self.send_bytes(200, data, content_type=utils.guess_mime(url))

    def handle_hls_resource(self, qs):
        sid = qs.get("sid", [""])[0]
        url = qs.get("url", [""])[0]

        with utils.GLOBAL_LOCK:
            session = utils.HLS_SESSIONS.get(sid)

        if session is None:
            return self.send_error(404, "session not found")
        if not url:
            return self.send_error(400, "missing url")

        try:
            data = session.get_resource(url)
        except Exception as e:
            return self.send_error(502, f"failed to fetch resource: {e}")

        return self.send_bytes(200, data, content_type=utils.guess_mime(url))

    def handle_mp4_video(self, qs):
        url = qs.get("url", [""])[0]
        referer = qs.get("referer", [""])[0]
        cache_mb = utils.parse_int(qs.get("cache_mb", ["1024"])[0], 1024, 64, 16384)
        chunk_mb = utils.parse_int(qs.get("chunk_mb", ["4"])[0], 4, 1, 64)
        prefetch_mb = utils.parse_int(qs.get("prefetch_mb", ["256"])[0], 256, 0, 8192)
        concurrency = utils.parse_int(qs.get("concurrency", ["6"])[0], 6, 1, 32)

        if not url:
            return self.send_error(400, "missing url")

        try:
            obj = get_mp4_object(url, cache_mb, chunk_mb, prefetch_mb, concurrency, referer)
        except Exception as e:
            return self.send_error(502, f"failed to open remote mp4: {e}")

        total = obj.total_size
        range_header = self.headers.get("Range")
        start, end, is_range = utils.parse_range_header(range_header, total)

        if start is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        obj.schedule_prefetch_from(end + 1)

        content_length = end - start + 1
        status_code = 206 if is_range else 200

        self.send_response(status_code)
        self.send_header("Content-Type", obj.content_type or "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        if is_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()

        first_chunk = start // obj.chunk_size
        last_chunk = end // obj.chunk_size

        try:
            for chunk_idx in range(first_chunk, last_chunk + 1):
                cs, ce = obj.chunk_range(chunk_idx)
                data = obj.get_chunk(chunk_idx)

                a = max(start, cs) - cs
                b = min(end, ce) - cs + 1

                self.wfile.write(data[a:b])
                self.wfile.flush()
                obj.schedule_prefetch_from(ce + 1)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            print("mp4 stream error:", e)


def main():
    utils.migrate_legacy_cache_layout()

    proxies = utils.setup_proxy_opener()

    print("Detected system proxies:")
    print(proxies if proxies else "No proxy detected")
    print()
    print("Cache root:", os.path.abspath(utils.CACHE_ROOT))
    print()
    print("Local direct hosts:", ", ".join(sorted(utils.LOCAL_BYPASS_HOSTS)))
    print()

    server = ThreadingHTTPServer((utils.HOST, utils.PORT), Handler)
    url = f"http://{utils.HOST}:{utils.PORT}/"

    print(f"Local Video Cache Player running at {url}")
    print("Close this terminal to stop.")
    print(f"Auto exit on page close: {'ON' if utils.AUTO_EXIT_ENABLED else 'OFF'}")

    webbrowser.open(url)
    threading.Thread(target=utils.auto_exit_monitor, args=(server,), daemon=True).start()
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
