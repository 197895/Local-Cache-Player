import math
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import utils


class MP4RangeObject:
    def __init__(self, url, cache_mb, chunk_mb, prefetch_mb, concurrency, referer):
        self.url = url
        self.referer = referer
        self.chunk_size = chunk_mb * 1024 * 1024
        self.max_cache_bytes = cache_mb * 1024 * 1024
        self.prefetch_bytes = prefetch_mb * 1024 * 1024
        self.concurrency = concurrency

        self.key = utils.sha1_text(f"{url}|{referer}|chunk={chunk_mb}|mp4")
        self.cache_dir = os.path.join(utils.CACHE_ROOT, "mp4", self.key)
        utils.safe_mkdir(self.cache_dir)

        self.lock = threading.RLock()
        self.chunk_locks = {}
        self.pending = set()
        self.executor = ThreadPoolExecutor(max_workers=concurrency)

        self.total_size = None
        self.content_type = "video/mp4"
        self.accept_ranges = False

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

        self.ensure_meta()

    def update_config(self, cache_mb, prefetch_mb):
        with self.lock:
            self.max_cache_bytes = cache_mb * 1024 * 1024
            self.prefetch_bytes = prefetch_mb * 1024 * 1024
            self.stats["last_access"] = time.time()

    def open_remote(self, method="GET", extra_headers=None, timeout=30):
        req = urllib.request.Request(
            self.url,
            method=method,
            headers=utils.make_headers(self.referer, extra_headers),
        )
        return utils.open_url(req, timeout=timeout)

    def ensure_meta(self):
        try:
            with self.open_remote(method="HEAD", timeout=15) as resp:
                cl = resp.headers.get("Content-Length")
                ct = resp.headers.get("Content-Type")
                ar = resp.headers.get("Accept-Ranges", "")
                if cl:
                    self.total_size = int(cl)
                if ct:
                    self.content_type = ct.split(";")[0].strip() or "video/mp4"
                if "bytes" in ar.lower():
                    self.accept_ranges = True
        except Exception:
            pass

        if self.total_size is None or not self.accept_ranges:
            try:
                with self.open_remote(method="GET", extra_headers={"Range": "bytes=0-0"}, timeout=20) as resp:
                    status = getattr(resp, "status", resp.getcode())
                    ct = resp.headers.get("Content-Type")
                    if ct:
                        self.content_type = ct.split(";")[0].strip() or "video/mp4"

                    if status == 206:
                        cr = utils.parse_content_range(resp.headers.get("Content-Range"))
                        if cr and cr[2] is not None:
                            self.total_size = cr[2]
                            self.accept_ranges = True
                        resp.read(1)
                    elif status == 200:
                        cl = resp.headers.get("Content-Length")
                        if cl:
                            self.total_size = int(cl)
                        self.accept_ranges = False
            except Exception as e:
                raise RuntimeError(f"metadata probe failed: {e}") from e

        if self.total_size is None:
            raise RuntimeError("cannot determine remote file size")
        if not self.accept_ranges:
            raise RuntimeError("remote server does not support HTTP Range")

    def chunk_path(self, idx):
        return os.path.join(self.cache_dir, f"{idx:012d}.chunk")

    def chunk_range(self, idx):
        start = idx * self.chunk_size
        end = min(self.total_size - 1, start + self.chunk_size - 1)
        return start, end

    def is_chunk_cached(self, idx):
        p = self.chunk_path(idx)
        if not os.path.exists(p):
            return False
        s, e = self.chunk_range(idx)
        return os.path.getsize(p) == e - s + 1

    def get_chunk_lock(self, idx):
        with self.lock:
            if idx not in self.chunk_locks:
                self.chunk_locks[idx] = threading.Lock()
            return self.chunk_locks[idx]

    def read_cached_chunk(self, idx):
        p = self.chunk_path(idx)
        os.utime(p, None)
        with open(p, "rb") as f:
            return f.read()

    def fetch_chunk(self, idx):
        start, end = self.chunk_range(idx)
        with self.open_remote(method="GET", extra_headers={"Range": f"bytes={start}-{end}"}, timeout=60) as resp:
            status = getattr(resp, "status", resp.getcode())
            if status != 206:
                raise RuntimeError(f"range request failed: HTTP {status}")
            data = resp.read()

        expected = end - start + 1
        if len(data) != expected:
            raise RuntimeError(f"incomplete chunk {idx}: got {len(data)}, expected {expected}")

        tmp = self.chunk_path(idx) + ".tmp"
        final = self.chunk_path(idx)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, final)

        with self.lock:
            self.stats["remote_fetch_ok"] += 1
            self.stats["bytes_from_remote"] += len(data)
            self.stats["last_access"] = time.time()

        self.evict_if_needed(protect={idx})
        return data

    def get_chunk(self, idx):
        lock = self.get_chunk_lock(idx)
        with lock:
            if self.is_chunk_cached(idx):
                with self.lock:
                    self.stats["cache_hit"] += 1
                    self.stats["last_access"] = time.time()
                return self.read_cached_chunk(idx)

            with self.lock:
                self.stats["cache_miss"] += 1

            try:
                return self.fetch_chunk(idx)
            except Exception as e:
                with self.lock:
                    self.stats["remote_fetch_err"] += 1
                    self.stats["last_error"] = str(e)
                raise

    def prefetch_chunk(self, idx):
        try:
            if self.is_chunk_cached(idx):
                return
            self.get_chunk(idx)
            with self.lock:
                self.stats["prefetch_done"] += 1
        except Exception as e:
            with self.lock:
                self.stats["last_error"] = str(e)
        finally:
            with self.lock:
                self.pending.discard(idx)

    def schedule_prefetch_from(self, byte_pos):
        if self.prefetch_bytes <= 0:
            return

        first = byte_pos // self.chunk_size
        count = max(1, math.ceil(self.prefetch_bytes / self.chunk_size))
        max_idx = (self.total_size - 1) // self.chunk_size

        with self.lock:
            for idx in range(first, min(max_idx + 1, first + count)):
                if idx in self.pending:
                    continue
                if self.is_chunk_cached(idx):
                    continue
                self.pending.add(idx)
                self.stats["prefetch_submitted"] += 1
                self.executor.submit(self.prefetch_chunk, idx)

    def evict_if_needed(self, protect=None):
        protect = protect or set()
        total = utils.cache_size_of_dir(self.cache_dir)
        if total <= self.max_cache_bytes:
            return

        files = []
        for name in os.listdir(self.cache_dir):
            if not name.endswith(".chunk"):
                continue
            try:
                idx = int(name.split(".")[0])
            except Exception:
                continue
            if idx in protect:
                continue
            p = os.path.join(self.cache_dir, name)
            try:
                files.append((os.path.getatime(p), idx, p, os.path.getsize(p)))
            except OSError:
                pass

        files.sort()

        for _, _, p, size in files:
            if total <= self.max_cache_bytes:
                break
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass

    def status(self):
        with self.lock:
            s = dict(self.stats)
            pending = len(self.pending)
            cache_used_bytes = utils.cache_size_of_dir(self.cache_dir)

        return {
            "type": "mp4",
            "key": self.key[:12],
            "total_size_mb": round(self.total_size / 1024 / 1024, 2),
            "content_type": self.content_type,
            "range_supported": self.accept_ranges,
            "chunk_mb": round(self.chunk_size / 1024 / 1024, 2),
            "cache_limit_mb": round(self.max_cache_bytes / 1024 / 1024, 2),
            "prefetch_mb": round(self.prefetch_bytes / 1024 / 1024, 2),
            "cache_used_bytes": cache_used_bytes,
            "cache_used_mb": round(cache_used_bytes / 1024 / 1024, 2),
            "pending_prefetch": pending,
            "concurrency": self.concurrency,
            **s,
            "bytes_from_remote_mb": round(s["bytes_from_remote"] / 1024 / 1024, 2),
        }


def get_mp4_object(url, cache_mb, chunk_mb, prefetch_mb, concurrency, referer):
    key = utils.sha1_text(f"{url}|{referer}|chunk={chunk_mb}|mp4")
    with utils.GLOBAL_LOCK:
        if key not in utils.MP4_OBJECTS:
            utils.MP4_OBJECTS[key] = MP4RangeObject(url, cache_mb, chunk_mb, prefetch_mb, concurrency, referer)
        else:
            utils.MP4_OBJECTS[key].update_config(cache_mb, prefetch_mb)
        return utils.MP4_OBJECTS[key]
