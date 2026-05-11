import os
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import utils


def is_master_playlist(text):
    return "#EXT-X-STREAM-INF" in text or "#EXT-X-MEDIA:" in text


def rewrite_uri_attr(line, base_url, sid):
    def repl(match):
        raw = match.group(1)
        abs_url = urllib.parse.urljoin(base_url, raw)
        return f'URI="/hls/resource?sid={urllib.parse.quote(sid)}&url={urllib.parse.quote(abs_url, safe="")}"'

    return re.sub(r'URI="([^"]+)"', repl, line)


class HLSSession:
    def __init__(self, playlist_url, cache_mb, prefetch_frags, concurrency, referer):
        self.playlist_url = playlist_url
        self.cache_mb = cache_mb
        self.max_cache_bytes = cache_mb * 1024 * 1024
        self.prefetch_frags = prefetch_frags
        self.concurrency = concurrency
        self.referer = referer

        self.sid = utils.sha1_text(f"{playlist_url}|{referer}|hls")
        self.cache_dir = os.path.join(utils.CACHE_ROOT, "hls", self.sid)
        utils.safe_mkdir(self.cache_dir)

        self.lock = threading.RLock()
        self.resource_locks = {}
        self.pending = set()
        self.segments = []
        self.executor = ThreadPoolExecutor(max_workers=concurrency)

        self.stats = {
            "cache_hit": 0,
            "cache_miss": 0,
            "remote_fetch_ok": 0,
            "remote_fetch_err": 0,
            "bytes_from_remote": 0,
            "prefetch_submitted": 0,
            "prefetch_done": 0,
            "last_error": "",
            "last_access": time.time(),
        }

    def update_config(self, cache_mb, prefetch_frags):
        with self.lock:
            self.cache_mb = cache_mb
            self.max_cache_bytes = cache_mb * 1024 * 1024
            self.prefetch_frags = prefetch_frags
            self.stats["last_access"] = time.time()

    def set_segments(self, segments):
        with self.lock:
            self.segments = list(segments)
            self.stats["last_access"] = time.time()

    def path_for_url(self, url):
        return os.path.join(self.cache_dir, utils.sha1_text(url) + ".bin")

    def get_lock_for_url(self, url):
        key = utils.sha1_text(url)
        with self.lock:
            if key not in self.resource_locks:
                self.resource_locks[key] = threading.Lock()
            return self.resource_locks[key]

    def is_cached(self, url):
        p = self.path_for_url(url)
        return os.path.exists(p) and os.path.getsize(p) > 0

    def read_cached(self, url):
        p = self.path_for_url(url)
        os.utime(p, None)
        with open(p, "rb") as f:
            return f.read()

    def evict_if_needed(self, protect_url=None):
        total = utils.cache_size_of_dir(self.cache_dir)
        if total <= self.max_cache_bytes:
            return

        protect_name = utils.sha1_text(protect_url) + ".bin" if protect_url else None
        files = []

        for name in os.listdir(self.cache_dir):
            if not name.endswith(".bin") or name == protect_name:
                continue
            p = os.path.join(self.cache_dir, name)
            try:
                files.append((os.path.getatime(p), p, os.path.getsize(p)))
            except OSError:
                pass

        files.sort()

        for _, p, size in files:
            if total <= self.max_cache_bytes:
                break
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass

    def fetch_and_cache(self, url):
        data, _, _, _ = utils.fetch_bytes(url, referer=self.referer, timeout=60)

        tmp = self.path_for_url(url) + ".tmp"
        final = self.path_for_url(url)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, final)

        with self.lock:
            self.stats["remote_fetch_ok"] += 1
            self.stats["bytes_from_remote"] += len(data)
            self.stats["last_access"] = time.time()

        self.evict_if_needed(protect_url=url)
        return data

    def get_resource(self, url):
        lock = self.get_lock_for_url(url)

        with lock:
            if self.is_cached(url):
                with self.lock:
                    self.stats["cache_hit"] += 1
                    self.stats["last_access"] = time.time()
                return self.read_cached(url)

            with self.lock:
                self.stats["cache_miss"] += 1

            try:
                return self.fetch_and_cache(url)
            except Exception as e:
                with self.lock:
                    self.stats["remote_fetch_err"] += 1
                    self.stats["last_error"] = str(e)
                raise

    def prefetch_one(self, idx):
        try:
            with self.lock:
                if idx < 0 or idx >= len(self.segments):
                    return
                url = self.segments[idx]

            if self.is_cached(url):
                return

            self.get_resource(url)

            with self.lock:
                self.stats["prefetch_done"] += 1
        except Exception as e:
            with self.lock:
                self.stats["last_error"] = str(e)
        finally:
            with self.lock:
                self.pending.discard(idx)

    def schedule_prefetch_from(self, start_idx):
        if self.prefetch_frags <= 0:
            return

        with self.lock:
            end = min(len(self.segments), start_idx + self.prefetch_frags)
            for idx in range(start_idx, end):
                if idx in self.pending:
                    continue
                if idx < 0 or idx >= len(self.segments):
                    continue
                if self.is_cached(self.segments[idx]):
                    continue

                self.pending.add(idx)
                self.stats["prefetch_submitted"] += 1
                self.executor.submit(self.prefetch_one, idx)

    def status(self):
        with self.lock:
            s = dict(self.stats)
            segments = len(self.segments)
            pending = len(self.pending)
            cache_used_bytes = utils.cache_size_of_dir(self.cache_dir)

        return {
            "type": "hls",
            "sid": self.sid[:12],
            "cache_limit_mb": self.cache_mb,
            "cache_used_bytes": cache_used_bytes,
            "cache_used_mb": round(cache_used_bytes / 1024 / 1024, 2),
            "segments": segments,
            "prefetch_frags": self.prefetch_frags,
            "pending_prefetch": pending,
            "concurrency": self.concurrency,
            **s,
            "bytes_from_remote_mb": round(s["bytes_from_remote"] / 1024 / 1024, 2),
        }


def get_hls_session(url, cache_mb, prefetch_frags, concurrency, referer):
    sid = utils.sha1_text(f"{url}|{referer}|hls")
    with utils.GLOBAL_LOCK:
        if sid not in utils.HLS_SESSIONS:
            utils.HLS_SESSIONS[sid] = HLSSession(url, cache_mb, prefetch_frags, concurrency, referer)
        else:
            utils.HLS_SESSIONS[sid].update_config(cache_mb, prefetch_frags)
        return utils.HLS_SESSIONS[sid]


def rewrite_playlist(text, playlist_url, session, cache_mb, prefetch_frags, concurrency, referer):
    lines = text.splitlines()
    rewritten = []
    segments = []
    master = is_master_playlist(text)

    for line in lines:
        stripped = line.strip()

        if not stripped:
            rewritten.append(line)
            continue

        if stripped.startswith("#EXT-X-KEY") or stripped.startswith("#EXT-X-MAP"):
            rewritten.append(rewrite_uri_attr(line, playlist_url, session.sid))
            continue

        if stripped.startswith("#"):
            rewritten.append(line)
            continue

        abs_url = urllib.parse.urljoin(playlist_url, stripped)

        if master:
            proxy = (
                f"/hls/playlist?url={urllib.parse.quote(abs_url, safe='')}"
                f"&cache_mb={cache_mb}"
                f"&prefetch_frags={prefetch_frags}"
                f"&concurrency={concurrency}"
                f"&referer={urllib.parse.quote(referer, safe='')}"
            )
            rewritten.append(proxy)
        else:
            idx = len(segments)
            segments.append(abs_url)
            rewritten.append(f"/hls/segment?sid={urllib.parse.quote(session.sid)}&i={idx}")

    if not master:
        session.set_segments(segments)
        session.schedule_prefetch_from(0)

    return "\n".join(rewritten) + "\n"
