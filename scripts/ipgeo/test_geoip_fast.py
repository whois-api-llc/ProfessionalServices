"""Tests for geoip_fast.py:  python3 -m unittest test_geoip_fast -v"""
import bisect, gzip, io, ipaddress, os, random, tempfile, unittest
import numpy as np
import geoip_fast as g

HEADER = "mark,isp,connectionType,country,region,city,lat,lng,postalCode,timezone,geonameId\n"

def row(mark, isp):
    return f'{mark},"{isp}",,US,R,C,1.0,2.0,1,-05:00,5\n'

class Base(unittest.TestCase):
    def make(self, rows, gz=False):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        src = os.path.join(d.name, "f.csv" + (".gz" if gz else ""))
        with (gzip.open if gz else open)(src, "wt", encoding="utf-8", newline="") as f:
            f.write(HEADER + "".join(row(*r) for r in rows))
        g.build(src, src + ".wxgeo")
        return g.GeoDB(src + ".wxgeo")
    def isp(self, db, ip):
        r = db.lookup(ip); return r and r["isp"]

class TestLookups(Base):
    def test_boundaries_and_last_row(self):
        db = self.make([(16777216, "A, Inc."), (16777472, "Bé"), (16778240, "C")])
        for ip, want in [("0.255.255.255", None), ("1.0.0.0", "A, Inc."), ("1.0.0.255", "A, Inc."),
                         ("1.0.1.0", "Bé"), ("1.0.3.255", "Bé"), ("1.0.4.0", "C"),
                         ("255.255.255.255", "C"), ("nope", None), ("1.2.3", None), ("", None),
                         ("2001:db8::1", None), ("::1", None), ("::ffff:1.0.1.7", "Bé")]:
            self.assertEqual(self.isp(db, ip), want, ip)
    def test_mixed_feed(self):
        v6 = int(ipaddress.ip_address("2001:db8::"))
        db = self.make([(0, "v4"), (16777216, "v4b"), (v6, "v6")])
        for ip, want in [("0.0.0.0", "v4"), ("9.9.9.9", "v4b"), ("2001:db8::1", "v6"),
                         ("ffff::", "v6"), ("::1", None), ("2001:db7::", None)]:
            self.assertEqual(self.isp(db, ip), want, ip)
            self.assertEqual((db.record(db.find([ip])[0]) or {}).get('isp'), want, ip)
        self.assertEqual(db.find(["2001:db8::1", "bad", "9.9.9.9"]).tolist(), [2, -1, 1])
    def test_unsorted_duplicates_merge_gzip(self):
        db = self.make([(300, "C"), (100, "old"), (100, "A"), (200, "A")], gz=True)
        self.assertEqual(len(db._marks), 2)
        self.assertEqual(db.record(db.find_v4_ints(np.array([250]))[0])["isp"], "A")
    def test_embedded_newline(self):
        db = self.make([(0, "two\nlines"), (10, "B")])
        self.assertEqual(self.isp(db, "0.0.0.10"), "B")
    def test_int_range_checked(self):
        db = self.make([(0, "A")])
        with self.assertRaises(ValueError): db.find_v4_ints(np.array([2**32]))
    def test_bulk(self):
        db = self.make([(16777216, "A, Inc.")]); out = io.BytesIO()
        self.assertEqual(g.bulk(db, io.StringIO("1.0.0.1\njunk\n"), out), (2, 1))
        lines = out.getvalue().decode().splitlines()
        self.assertEqual(lines[1], '1.0.0.1,"A, Inc.",,US,R,C,1.0,2.0,1,-05:00,5')
        self.assertEqual(lines[2], "junk,,,,,,,,,,")

class TestAgainstReference(Base):
    """Random feeds compared with a plain bisect over Python ints."""
    def check(self, lo, hi, to_ip):
        r = random.Random(3)
        marks = sorted(r.randrange(lo, hi) for _ in range(5000)); marks = sorted(set(marks))
        rows = [(m, f"n{r.randrange(500)}") for m in marks]
        db = self.make(rows)
        q = [r.randrange(lo, hi) for _ in range(20000)]
        q += [m + d for m in marks for d in (-1, 0, 1) if lo <= m + d < hi]
        text = [str(to_ip(x)) for x in q]
        got = db.find(text)
        self.assertEqual([db._find_one(t) for t in text], got.tolist())   # single == bulk
        for x, i in zip(q, got.tolist()):
            k = bisect.bisect_right(marks, x) - 1
            self.assertEqual(None if i < 0 else db.record(i)["isp"], None if k < 0 else rows[k][1])
    def test_v4(self): self.check(0, 2**32, ipaddress.IPv4Address)
    def test_v6(self): self.check(2**124, 2**127, ipaddress.IPv6Address)
    def test_v6_clustered(self): self.check(2**125, 2**125 + 2**40, ipaddress.IPv6Address)

if __name__ == "__main__":
    unittest.main()
