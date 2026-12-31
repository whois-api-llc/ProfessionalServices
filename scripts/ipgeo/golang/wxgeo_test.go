package wxgeo

import (
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"fmt"
	"math/big"
	"math/rand"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"testing"
)

const header = "mark,isp,connectionType,country,region,city,lat,lng,postalCode,timezone,geonameId\n"

type row struct{ mark, isp string }

func makeDB(t testing.TB, gz bool, rows ...row) (*DB, BuildStats) {
	t.Helper()
	var text bytes.Buffer
	text.WriteString(header)
	for _, r := range rows {
		fmt.Fprintf(&text, "%s,\"%s\",,US,R,C,1.0,2.0,1,-05:00,5\n", r.mark, r.isp)
	}
	src := filepath.Join(t.TempDir(), "f.csv")
	data := text.Bytes()
	if gz {
		src += ".gz"
		var z bytes.Buffer
		w := gzip.NewWriter(&z)
		w.Write(data)
		w.Close()
		data = z.Bytes()
	}
	if err := os.WriteFile(src, data, 0o600); err != nil {
		t.Fatal(err)
	}
	stats, err := Build(src, src+".wxgeo")
	if err != nil {
		t.Fatal(err)
	}
	db, err := Open(src + ".wxgeo")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	return db, stats
}

func mark(ip string) string {
	return new(big.Int).SetBytes(netip.MustParseAddr(ip).AsSlice()).String()
}

// check takes pairs of address and expected isp; "" means not found.
func check(t *testing.T, db *DB, pairs ...string) {
	t.Helper()
	for i := 0; i < len(pairs); i += 2 {
		if got := db.Lookup(pairs[i]).Get("isp"); got != pairs[i+1] {
			t.Errorf("%s: got %q, want %q", pairs[i], got, pairs[i+1])
		}
	}
}

func TestBoundariesAndLastRow(t *testing.T) {
	db, _ := makeDB(t, false, row{"16777216", "A, Inc."}, row{"16777472", "Bé"}, row{"16778240", "C"})
	check(t, db, "0.255.255.255", "", "1.0.0.0", "A, Inc.", "1.0.0.255", "A, Inc.",
		"1.0.1.0", "Bé", "1.0.3.255", "Bé", "1.0.4.0", "C", "255.255.255.255", "C",
		"nope", "", "1.2.3", "", "", "", "01.0.0.1", "", "2001:db8::1", "", "::1", "",
		"::ffff:1.0.1.7", "Bé")
}

func TestMixedFeed(t *testing.T) {
	db, _ := makeDB(t, false, row{"0", "v4"}, row{"16777216", "v4b"}, row{mark("2001:db8::"), "v6"})
	check(t, db, "0.0.0.0", "v4", "9.9.9.9", "v4b", "2001:db8::1", "v6",
		"2001:db8::1%eth0", "v6", "ffff::", "v6", "::1", "", "2001:db7::", "")
}

func TestUnsortedDuplicatesMergeGzip(t *testing.T) {
	db, s := makeDB(t, true, row{"300", "C"}, row{"100", "old"}, row{"100", "A"}, row{"200", "A"})
	if s.Rows != 4 || s.Ranges != 2 || s.DuplicateMarks != 1 || !s.WasUnsorted {
		t.Errorf("stats: %+v", s)
	}
	check(t, db, "0.0.0.99", "", "0.0.0.250", "A", "0.0.1.44", "C")
}

func TestQuotesAndNewlinesInFields(t *testing.T) {
	db, _ := makeDB(t, false, row{"0", "two\nlines"}, row{"10", `say ""hi""`})
	check(t, db, "0.0.0.1", "two\nlines", "0.0.0.10", `say "hi"`)
}

func TestBadInputIsAnError(t *testing.T) {
	src := filepath.Join(t.TempDir(), "f.csv")
	dst := src + ".wxgeo"
	for _, text := range []string{"", "ip,isp\n1,x\n", header, "mark,isp\nx,y\n", "mark,isp\n-1,y\n", "mark,isp\n1,\"y\n"} {
		os.WriteFile(src, []byte(text), 0o600)
		if _, err := Build(src, dst); err == nil {
			t.Errorf("no error for %q", text)
		}
		if _, err := os.Stat(dst); err == nil {
			t.Errorf("output left behind for %q", text)
		}
	}
	os.WriteFile(src, []byte("mark,isp\n1,y\n"), 0o600)
	if _, err := Build(src, dst); err != nil {
		t.Fatal(err)
	}
	data, _ := os.ReadFile(dst)
	for _, cut := range []int{0, 4, 11, 40, len(data) - 1} {
		os.WriteFile(src, data[:cut], 0o600)
		if _, err := Open(src); err == nil {
			t.Errorf("no error when truncated to %d bytes", cut)
		}
	}
}

func TestBulkKeepsOrderAndRows(t *testing.T) {
	db, _ := makeDB(t, false, row{"16777216", "A, Inc."})
	var out strings.Builder
	total, missing, err := db.Bulk(strings.NewReader("1.0.0.1\r\njunk\n\na,b\n1.0.0.2"), &out, 3)
	if err != nil || total != 5 || missing != 3 {
		t.Fatal(total, missing, err)
	}
	tail := `"A, Inc.",,US,R,C,1.0,2.0,1,-05:00,5` + "\n"
	want := "ip," + header[5:] + "1.0.0.1," + tail + "junk,,,,,,,,,,\n,,,,,,,,,,\n\"a,b\",,,,,,,,,,\n1.0.0.2," + tail
	if out.String() != want {
		t.Errorf("got\n%s\nwant\n%s", out.String(), want)
	}
}

// Random feeds compared with a direct search over the source rows.
func TestMatchesReference(t *testing.T) {
	r := rand.New(rand.NewSource(7))
	addr := func(k key128) netip.Addr {
		var b [16]byte
		binary.BigEndian.PutUint64(b[:], k.hi)
		binary.BigEndian.PutUint64(b[8:], k.lo)
		if k.hi == 0 && k.lo < 1<<32 {
			return netip.AddrFrom4([4]byte(b[12:]))
		}
		return netip.AddrFrom16(b)
	}
	for name, random := range map[string]func() key128{
		"v4":           func() key128 { return key128{0, uint64(r.Uint32())} },
		"v4 clustered": func() key128 { return key128{0, uint64(r.Intn(256))} },
		"v6":           func() key128 { return key128{1<<61 + r.Uint64()>>4, r.Uint64()} },
		"v6 clustered": func() key128 { return key128{1 << 61, r.Uint64() >> 24} },
	} {
		marks := make([]key128, 3000)
		for i := range marks {
			marks[i] = random()
		}
		slices.SortFunc(marks, compare128)
		rows := make([]row, len(marks))
		for i, m := range marks {
			rows[i] = row{mark(addr(m).String()), fmt.Sprintf("n%d", i%200)}
		}
		db, _ := makeDB(t, false, rows...)
		queries := slices.Clone(marks)
		for _, m := range marks {
			if m.lo > 0 {
				queries = append(queries, key128{m.hi, m.lo - 1})
			}
			if m.lo < 1<<32-1 {
				queries = append(queries, key128{m.hi, m.lo + 1})
			}
		}
		for range 5000 {
			queries = append(queries, random())
		}
		for _, q := range queries {
			want := ""
			if i := sort.Search(len(marks), func(i int) bool { return compare128(marks[i], q) > 0 }); i > 0 {
				want = rows[i-1].isp
			}
			if got := db.Lookup(addr(q).String()).Get("isp"); got != want {
				t.Fatalf("%s: %s: got %q, want %q", name, addr(q), got, want)
			}
		}
		addrs := []netip.Addr{{}}
		var ints []uint32
		for _, q := range queries {
			addrs = append(addrs, addr(q), netip.AddrFrom16(addr(q).As16()))
			ints = append(ints, uint32(q.lo))
		}
		for i, id := range db.FindMany(addrs) {
			if want := db.Find(addrs[i]); id != want {
				t.Fatalf("%s: FindMany(%s) = %d, want %d", name, addrs[i], id, want)
			}
		}
		for i, id := range db.FindManyV4(ints) {
			if want := db.FindV4Int(ints[i]); id != want {
				t.Fatalf("%s: FindManyV4(%d) = %d, want %d", name, ints[i], id, want)
			}
		}
	}
}
