#!/usr/bin/env python3
"""
geoip_fast.py - fast IP lookups against the WhoisXML API IP Geolocation CSV feed.

    python3 geoip_fast.py build  geoip.csv[.gz] geoip.wxgeo     # once per feed release
    python3 geoip_fast.py lookup geoip.wxgeo 8.8.8.8 2001:db8::1
    python3 geoip_fast.py bulk   geoip.wxgeo ips.txt out.csv    # "-" = stdin/stdout

Only dependency: numpy. See README.md for how it works.
"""
import argparse
import bisect
import csv
import gzip
import ipaddress
import json
import mmap
import os
import socket
import struct
import sys
import time
from array import array
from functools import partial
from itertools import islice

import numpy as np

MAGIC = b"WXGEO\x00\x00\x01"        # last byte = format version
V4_LIMIT = 1 << 32
V6_LIMIT = 1 << 128
BATCH = 500_000                     # IPs per batch in `bulk`

_pton4 = partial(socket.inet_pton, socket.AF_INET)


# --------------------------------------------------------------------- build

def _read_feed(path):
    """Yield (mark, rest_of_line). First yield is the header as (None, columns)."""
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rb") as f:
        header = f.readline().decode("utf-8-sig").rstrip("\r\n")
        columns = next(csv.reader([header]), [])
        if not columns or columns[0] != "mark":
            raise ValueError(f"{path}: expected first column 'mark', got {columns[:1]}")
        yield None, columns[1:]
        line_no = 1
        for line in f:
            line_no += 1
            # A quoted field may legally contain a newline: keep joining until quotes balance.
            while line.count(b'"') & 1:
                more = f.readline()
                if not more:
                    raise ValueError(f"{path}: unterminated quote near line {line_no}")
                line += more
                line_no += 1
            line = line.rstrip(b"\r\n")
            if not line:
                continue
            mark, _, rest = line.partition(b",")
            try:
                yield int(mark.strip(b'"')), rest
            except ValueError:
                raise ValueError(f"{path}: line {line_no}: bad mark {mark[:40]!r}") from None


def build(src, dst):
    t0 = time.time()
    feed = _read_feed(src)
    _, columns = next(feed)

    marks4 = array("I")             # used until the first mark that needs more than 32 bits
    marks6 = None                   # then 16-byte big-endian keys
    rec_ids = array("I")
    records = {}                    # raw CSV tail -> record id (each distinct tail stored once)

    for mark, tail in feed:
        if marks6 is None:
            if 0 <= mark < V4_LIMIT:
                marks4.append(mark)
            else:
                marks6 = bytearray()
                for m in marks4:
                    marks6 += m.to_bytes(16, "big")
                marks4 = None
        if marks6 is not None:
            if not 0 <= mark < V6_LIMIT:
                raise ValueError(f"mark out of range: {mark}")
            marks6 += mark.to_bytes(16, "big")
        rec_ids.append(records.setdefault(tail, len(records)))

    rows = len(rec_ids)
    if not rows:
        raise ValueError(f"{src}: no data rows")
    marks = (np.frombuffer(marks4, dtype="<u4") if marks6 is None
             else np.frombuffer(marks6, dtype="S16"))
    ids = np.frombuffer(rec_ids, dtype="<u4")

    # The feed should be sorted. If not, sort it (stable) instead of failing.
    if not bool(np.all(marks[:-1] <= marks[1:])):
        print("note: feed was not sorted by mark; sorting", file=sys.stderr)
        order = np.argsort(marks, kind="stable")
        marks, ids = marks[order], ids[order]

    # Duplicate mark: the earlier row is a zero-length range, so the last row wins.
    keep = np.ones(rows, dtype=bool)
    keep[:-1] = marks[:-1] != marks[1:]
    dupes = rows - int(keep.sum())
    marks, ids = marks[keep], ids[keep]

    # Neighbouring ranges with identical data are one range.
    keep = np.ones(len(ids), dtype=bool)
    keep[1:] = ids[1:] != ids[:-1]
    marks, ids = marks[keep], ids[keep]

    offsets = np.zeros(len(records) + 1, dtype="<u8")
    np.cumsum(np.fromiter(map(len, records), dtype="<u8", count=len(records)), out=offsets[1:])

    sections = {"marks": marks, "ids": ids, "offsets": offsets}
    layout, pos = {}, 0
    for name, arr in sections.items():
        layout[name] = {"dtype": arr.dtype.str, "count": len(arr), "pos": pos}
        pos += -(-arr.nbytes // 64) * 64
    layout["blob"] = {"pos": pos, "size": int(offsets[-1])}
    meta = json.dumps({"columns": columns, "layout": layout, "source_rows": rows,
                       "built": int(time.time())}).encode()
    data_start = -(-(12 + len(meta)) // 64) * 64

    tmp = f"{dst}.tmp{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write((MAGIC + struct.pack("<I", len(meta)) + meta).ljust(data_start, b"\0"))
            for name, arr in sections.items():
                f.seek(data_start + layout[name]["pos"])
                arr.tofile(f)
            f.seek(data_start + pos)
            f.writelines(records)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)        # atomic: running readers keep the old file
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    print(f"{rows:,} rows -> {len(marks):,} ranges, {len(records):,} distinct records, "
          f"{dupes:,} duplicate marks; {os.path.getsize(dst)/1e6:,.0f} MB "
          f"in {time.time()-t0:.1f}s", file=sys.stderr)


# -------------------------------------------------------------------- lookup

class GeoDB:
    """Read-only, memory-mapped database. Opening is instant at any size."""

    def __init__(self, path):
        with open(path, "rb") as f:
            self._mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        if self._mm[:8] != MAGIC:
            raise ValueError(f"{path} is not a wxgeo file; create one with 'build'")
        (n,) = struct.unpack_from("<I", self._mm, 8)
        meta = json.loads(self._mm[12:12 + n])
        start = -(-(12 + n) // 64) * 64
        self.columns = meta["columns"]

        def section(name):
            s = meta["layout"][name]
            return np.frombuffer(self._mm, dtype=s["dtype"], count=s["count"],
                                 offset=start + s["pos"])

        self._marks, self._ids, self._off = map(section, ("marks", "ids", "offsets"))
        self._blob = start + meta["layout"]["blob"]["pos"]
        self.is_v4_only = self._marks.dtype.kind == "u"
        # Plain-Python views for one-at-a-time lookups, where numpy's per-call cost dominates.
        self._marks_at = start + meta["layout"]["marks"]["pos"]
        self._marks_view = memoryview(self._marks) if self.is_v4_only else None
        self._ids_view = memoryview(self._ids)
        # Position of the first real IPv6 range, so an IPv6 address never matches an IPv4 row.
        self._first_v6 = (len(self._marks) if self.is_v4_only else
                          int(np.searchsorted(self._marks,
                                              np.array(V4_LIMIT.to_bytes(16, "big"), "S16"))))

    # Every finder returns an array of record ids; -1 means "not in the feed".

    def _find(self, keys):
        # Sorting the keys first turns random memory access into a sequential sweep.
        order = np.argsort(keys)
        pos = np.empty(len(keys), dtype=np.int64)
        pos[order] = np.searchsorted(self._marks, keys[order], side="right") - 1
        return pos

    def _to_ids(self, pos, valid):
        out = np.full(len(pos), -1, dtype=np.int64)
        out[valid] = self._ids[pos[valid]]
        return out

    def find_v4_ints(self, ints):
        """Record ids for a numpy array of IPv4 addresses held as integers."""
        ints = np.asarray(ints)
        if ints.dtype != np.uint32:
            if ints.size and (ints.min() < 0 or ints.max() >= V4_LIMIT):
                raise ValueError("IPv4 integers must be in 0..2**32-1")
            ints = ints.astype(np.uint32)
        if self.is_v4_only:
            keys = ints
        else:
            raw = np.zeros((len(ints), 4), dtype=">u4")
            raw[:, 3] = ints
            keys = raw.view("S16").ravel()
        pos = self._find(keys)
        return self._to_ids(pos, pos >= 0)

    def find_v6_packed(self, packed):
        """Record ids for IPv6 addresses given as concatenated 16-byte values."""
        keys = np.frombuffer(packed, dtype="S16")
        if self.is_v4_only:
            return np.full(len(keys), -1, dtype=np.int64)
        pos = self._find(keys)
        return self._to_ids(pos, pos >= self._first_v6)

    def find(self, ips):
        """Record ids for a list of IP strings (IPv4 and IPv6 may be mixed)."""
        try:                                        # fast path: everything is IPv4
            packed = b"".join(map(_pton4, ips))
            return self.find_v4_ints(np.frombuffer(packed, ">u4").astype(np.uint32))
        except (OSError, ValueError):
            pass
        v4, v4_at, v6, v6_at = [], [], [], []
        for i, text in enumerate(ips):
            try:
                ip = ipaddress.ip_address(text)
            except ValueError:
                continue                            # invalid -> stays -1
            if ip.version == 6:
                ip = ip.ipv4_mapped or ip           # ::ffff:1.2.3.4 is an IPv4 address
            if ip.version == 4:
                v4.append(int(ip)); v4_at.append(i)
            else:
                v6.append(ip.packed); v6_at.append(i)
        out = np.full(len(ips), -1, dtype=np.int64)
        if v4:
            out[v4_at] = self.find_v4_ints(np.array(v4, dtype=np.uint32))
        if v6:
            out[v6_at] = self.find_v6_packed(b"".join(v6))
        return out

    def raw(self, rec_id):
        """The original CSV text (everything after 'mark') as bytes."""
        a, b = int(self._off[rec_id]), int(self._off[rec_id + 1])
        return self._mm[self._blob + a:self._blob + b]

    def record(self, rec_id):
        """A record as a dict, or None for -1."""
        if rec_id < 0:
            return None
        return dict(zip(self.columns, next(csv.reader([self.raw(rec_id).decode("utf-8")]))))

    def lookup(self, ip):
        """One IP string -> dict, or None if invalid or not in the feed."""
        return self.record(self._find_one(ip))

    def _key(self, i):
        a = self._marks_at + 16 * i
        return self._mm[a:a + 16]

    def _find_one(self, text):
        try:
            packed, is_v4 = _pton4(text), True
        except (OSError, ValueError):
            try:
                ip = ipaddress.ip_address(text)
            except ValueError:
                return -1
            if ip.version == 6:
                ip = ip.ipv4_mapped or ip
            packed, is_v4 = ip.packed, ip.version == 4
        if self.is_v4_only:
            if not is_v4:
                return -1
            pos = bisect.bisect_right(self._marks_view, int.from_bytes(packed, "big")) - 1
        else:
            pos = bisect.bisect_right(range(len(self._marks)), packed.rjust(16, b"\0"),
                                      key=self._key) - 1
        if pos < (0 if is_v4 else self._first_v6):
            return -1
        return self._ids_view[pos]


# ---------------------------------------------------------------------- bulk

def bulk(db, fin, fout):
    """Append geolocation columns to each IP (one per line). Returns (total, not_found)."""
    fout.write((",".join(["ip"] + db.columns) + "\n").encode())
    empty = b"," * (len(db.columns) - 1)
    total = missing = 0
    while True:
        ips = [line.strip() for line in islice(fin, BATCH)]
        if not ips:
            return total, missing
        ids = db.find(ips)
        distinct, inverse = np.unique(ids, return_inverse=True)
        tails = [empty if i < 0 else db.raw(i) for i in distinct.tolist()]
        fout.write(b"".join([b"%b,%b\n" % (ip.encode(), tails[k])
                             for ip, k in zip(ips, inverse.tolist())]))
        total += len(ips)
        missing += int((ids < 0).sum())


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("build", help="convert the CSV feed (.csv or .csv.gz)")
    s.add_argument("csv"); s.add_argument("db")
    s = sub.add_parser("lookup", help="look up a few addresses")
    s.add_argument("db"); s.add_argument("ip", nargs="+")
    s = sub.add_parser("bulk", help="look up a file of addresses, one per line")
    s.add_argument("db"); s.add_argument("ips"); s.add_argument("out")
    a = p.parse_args()

    if a.cmd == "build":
        build(a.csv, a.db)
    elif a.cmd == "lookup":
        db = GeoDB(a.db)
        for ip in a.ip:
            print(json.dumps({"ip": ip, "geo": db.lookup(ip)}, ensure_ascii=False))
    else:
        db = GeoDB(a.db)
        t0 = time.time()
        fin = sys.stdin if a.ips == "-" else open(a.ips, encoding="utf-8")
        fout = sys.stdout.buffer if a.out == "-" else open(a.out, "wb")
        with fin, fout:
            total, missing = bulk(db, fin, fout)
        dt = max(time.time() - t0, 1e-9)
        print(f"{total:,} IPs in {dt:.1f}s ({total/dt:,.0f}/s), {missing:,} not found or invalid",
              file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as e:
        sys.exit(f"error: {e}")
