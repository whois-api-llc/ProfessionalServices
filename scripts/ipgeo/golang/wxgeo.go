// Package wxgeo does fast IP lookups against the WhoisXML API IP Geolocation CSV feed.
//
// Build converts the CSV into a .wxgeo file; Open reads one and looks addresses up in it.
// The file format is shared with the Python and Rust versions. See README-golang.md.
package wxgeo

import (
	"bytes"
	"encoding/binary"
	"encoding/csv"
	"encoding/json"
	"fmt"
	"net/netip"
	"slices"
	"sort"
	"strings"
)

const magic = "WXGEO\x00\x00\x01" // last byte = format version

// NotFound is the record id returned for addresses the feed does not cover.
const NotFound = -1

type section struct {
	Dtype string `json:"dtype,omitempty"`
	Count int    `json:"count,omitempty"`
	Pos   int    `json:"pos"`
	Size  int    `json:"size,omitempty"`
}

type metadata struct {
	Columns    []string           `json:"columns"`
	Layout     map[string]section `json:"layout"`
	SourceRows int                `json:"source_rows"`
	Built      int64              `json:"built"`
}

// DB is a read-only, memory-mapped database. Opening is instant at any size, and one
// DB can be used by many goroutines at once.
type DB struct {
	data    []byte
	columns []string
	marks   []byte
	ids     []byte
	offsets []byte
	blob    []byte
	n       int
	v4Only  bool
	firstV6 int // first real IPv6 range, so IPv6 never matches an IPv4 row
}

// Field is one column of a record.
type Field struct{ Name, Value string }

// Record is a location: the feed's columns, except mark, in feed order.
type Record []Field

// Get returns the value of a column such as "country", or "" if there is no such column.
func (r Record) Get(column string) string {
	for _, f := range r {
		if f.Name == column {
			return f.Value
		}
	}
	return ""
}

func align64(n int) int { return (n + 63) / 64 * 64 }

// Open maps a .wxgeo file. Call Close when finished with it.
func Open(path string) (*DB, error) {
	data, err := mapFile(path)
	if err != nil {
		return nil, err
	}
	db, err := parse(data)
	if err != nil {
		unmapFile(data)
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return db, nil
}

func parse(data []byte) (*DB, error) {
	if len(data) < 12 || string(data[:8]) != magic {
		return nil, fmt.Errorf("not a wxgeo file; create one with 'build'")
	}
	damaged := fmt.Errorf("damaged wxgeo file")
	metaEnd := 12 + int(binary.LittleEndian.Uint32(data[8:]))
	if metaEnd > len(data) {
		return nil, damaged
	}
	var meta metadata
	if json.Unmarshal(data[12:metaEnd], &meta) != nil {
		return nil, damaged
	}
	start := align64(metaEnd)
	ok := true
	part := func(name string, width int) []byte {
		s, found := meta.Layout[name]
		size := s.Size
		if width > 0 {
			ok = ok && s.Count >= 0 && s.Count <= len(data)/width
			size = s.Count * width
		}
		if !ok || !found || s.Pos < 0 || size < 0 || start > len(data) ||
			s.Pos > len(data)-start || size > len(data)-start-s.Pos {
			ok = false
			return nil
		}
		return data[start+s.Pos:][:size]
	}
	marks := meta.Layout["marks"]
	width := map[string]int{"<u4": 4, "|S16": 16}[marks.Dtype]
	if width == 0 || marks.Count != meta.Layout["ids"].Count {
		return nil, damaged
	}
	db := &DB{
		data: data, columns: meta.Columns, n: marks.Count, v4Only: width == 4,
		marks: part("marks", width), ids: part("ids", 4),
		offsets: part("offsets", 8), blob: part("blob", 0),
	}
	if !ok {
		return nil, damaged
	}
	db.firstV6 = db.n
	if !db.v4Only {
		db.firstV6 = db.upperBound16(0, 1<<32-1)
	}
	return db, nil
}

// Close releases the file. The DB must not be used afterwards.
func (db *DB) Close() error {
	data := db.data
	*db = DB{}
	return unmapFile(data)
}

// Columns returns the column names, without mark.
func (db *DB) Columns() []string { return db.columns }

// upperBound4 and upperBound16 return how many marks are not greater than the key.
func (db *DB) upperBound4(key uint32) int {
	return sort.Search(db.n, func(i int) bool {
		return binary.LittleEndian.Uint32(db.marks[i*4:]) > key
	})
}

func (db *DB) upperBound16(hi, lo uint64) int {
	return sort.Search(db.n, func(i int) bool {
		m := db.marks[i*16:]
		if h := binary.BigEndian.Uint64(m); h != hi {
			return h > hi
		}
		return binary.BigEndian.Uint64(m[8:]) > lo
	})
}

func (db *DB) idAt(i int) int {
	return int(binary.LittleEndian.Uint32(db.ids[i*4:]))
}

// FindV4Int returns the record id for an IPv4 address held as an integer
// (8.8.8.8 = 134744072), or NotFound.
func (db *DB) FindV4Int(ip uint32) int {
	var i int
	if db.v4Only {
		i = db.upperBound4(ip)
	} else {
		i = db.upperBound16(0, uint64(ip))
	}
	if i == 0 {
		return NotFound
	}
	return db.idAt(i - 1)
}

// Find returns the record id for an address, or NotFound.
func (db *DB) Find(ip netip.Addr) int {
	ip = ip.Unmap() // ::ffff:1.2.3.4 is an IPv4 address
	if ip.Is4() {
		b := ip.As4()
		return db.FindV4Int(binary.BigEndian.Uint32(b[:]))
	}
	if !ip.IsValid() || db.v4Only {
		return NotFound
	}
	b := ip.As16()
	i := db.upperBound16(binary.BigEndian.Uint64(b[:]), binary.BigEndian.Uint64(b[8:]))
	if i <= db.firstV6 {
		return NotFound
	}
	return db.idAt(i - 1)
}

type query struct {
	key   key128
	index int
}

// FindMany returns the record id, or NotFound, for each address, in input order. It is
// much faster than calling Find in a loop: the addresses are sorted first, so memory is
// read in order. Invalid (zero) addresses give NotFound.
func (db *DB) FindMany(ips []netip.Addr) []int {
	ids := make([]int, len(ips))
	v4 := make([]uint64, 0, len(ips)) // address in the high half, index in the low half
	var v6 []query
	for i, ip := range ips {
		ids[i] = NotFound
		ip = ip.Unmap()
		if ip.Is4() {
			b := ip.As4()
			v4 = append(v4, uint64(binary.BigEndian.Uint32(b[:]))<<32|uint64(uint32(i)))
		} else if ip.IsValid() && !db.v4Only {
			b := ip.As16()
			v6 = append(v6, query{key128{binary.BigEndian.Uint64(b[:]), binary.BigEndian.Uint64(b[8:])}, i})
		}
	}
	db.sweepV4(v4, ids)
	slices.SortFunc(v6, func(a, b query) int { return compare128(a.key, b.key) })
	at := db.firstV6
	for _, q := range v6 {
		if at = db.advance(at, q.key); at > db.firstV6 {
			ids[q.index] = db.idAt(at - 1)
		}
	}
	return ids
}

// FindManyV4 is FindMany for IPv4 addresses held as integers.
func (db *DB) FindManyV4(ips []uint32) []int {
	ids := make([]int, len(ips))
	keys := make([]uint64, len(ips))
	for i, ip := range ips {
		ids[i] = NotFound
		keys[i] = uint64(ip)<<32 | uint64(uint32(i))
	}
	db.sweepV4(keys, ids)
	return ids
}

func (db *DB) sweepV4(keys []uint64, ids []int) {
	slices.Sort(keys)
	at := 0
	for _, k := range keys {
		if at = db.advance(at, key128{0, k >> 32}); at > 0 {
			ids[uint32(k)] = db.idAt(at - 1)
		}
	}
}

func (db *DB) markNotAfter(i int, key key128) bool {
	if db.v4Only {
		return uint64(binary.LittleEndian.Uint32(db.marks[i*4:])) <= key.lo
	}
	m := db.marks[i*16:]
	if hi := binary.BigEndian.Uint64(m); hi != key.hi {
		return hi < key.hi
	}
	return binary.BigEndian.Uint64(m[8:]) <= key.lo
}

// advance returns how many marks are not greater than key, given that the first lo are
// not. It steps forward in growing strides, then binary searches the last stride.
func (db *DB) advance(lo int, key key128) int {
	hi := lo
	for step := 1; hi < db.n && db.markNotAfter(hi, key); step *= 2 {
		lo = hi + 1
		hi = min(lo+step, db.n)
	}
	for lo < hi {
		mid := lo + (hi-lo)/2
		if db.markNotAfter(mid, key) {
			lo = mid + 1
		} else {
			hi = mid
		}
	}
	return lo
}

// Raw returns the original CSV text of a record (everything after mark). It points into
// the mapped file: do not modify it or keep it after Close.
func (db *DB) Raw(id int) []byte {
	from := binary.LittleEndian.Uint64(db.offsets[id*8:])
	to := binary.LittleEndian.Uint64(db.offsets[id*8+8:])
	return db.blob[from:to:to]
}

// Record returns the location for a record id, or nil for NotFound.
func (db *DB) Record(id int) Record {
	if id < 0 {
		return nil
	}
	values, _ := splitCSV(db.Raw(id))
	rec := make(Record, 0, len(db.columns))
	for i, name := range db.columns {
		if i < len(values) {
			rec = append(rec, Field{name, values[i]})
		}
	}
	return rec
}

// Lookup finds an address given as text. It returns nil if the address is invalid or
// not in the feed.
func (db *DB) Lookup(ip string) Record {
	addr, err := netip.ParseAddr(ip)
	if err != nil {
		return nil
	}
	return db.Record(db.Find(addr))
}

func splitCSV(line []byte) ([]string, error) {
	r := csv.NewReader(bytes.NewReader(line))
	r.LazyQuotes = true
	return r.Read()
}

func csvField(b []byte) string {
	return `"` + strings.ReplaceAll(string(b), `"`, `""`) + `"`
}
