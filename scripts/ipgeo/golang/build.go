package wxgeo

import (
	"bufio"
	"bytes"
	"cmp"
	"compress/gzip"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"hash/maphash"
	"io"
	"math"
	"math/big"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
)

// BuildStats says what Build did.
type BuildStats struct {
	Rows, Ranges, Records, DuplicateMarks int
	WasUnsorted                           bool
	FileSize                              int64
}

// records stores each distinct record once: a small hash table of record ids. The text
// itself lives only in blob, which is written to the file as is.
type records struct {
	blob    []byte
	offsets []uint64
	slots   []uint32 // 0 = empty, otherwise id + 1
	seed    maphash.Seed
}

func (r *records) count() int { return len(r.offsets) - 1 }

func (r *records) get(id int) []byte { return r.blob[r.offsets[id]:r.offsets[id+1]] }

func (r *records) slot(text []byte) int {
	mask := len(r.slots) - 1
	i := int(maphash.Bytes(r.seed, text)) & mask
	for r.slots[i] != 0 && !bytes.Equal(r.get(int(r.slots[i])-1), text) {
		i = (i + 1) & mask
	}
	return i
}

func (r *records) id(text []byte) uint32 {
	i := r.slot(text)
	if r.slots[i] == 0 {
		if (r.count()+1)*2 > len(r.slots) {
			r.slots = make([]uint32, len(r.slots)*2)
			for id := range r.count() {
				r.slots[r.slot(r.get(id))] = uint32(id) + 1
			}
			i = r.slot(text)
		}
		r.blob = append(r.blob, text...)
		r.offsets = append(r.offsets, uint64(len(r.blob)))
		r.slots[i] = uint32(r.count())
	}
	return r.slots[i] - 1
}

type key128 struct{ hi, lo uint64 }

func compare128(a, b key128) int {
	return cmp.Or(cmp.Compare(a.hi, b.hi), cmp.Compare(a.lo, b.lo))
}

func parseMark(text string) (key128, bool) {
	text = strings.Trim(text, `"`)
	if n, err := strconv.ParseUint(text, 10, 64); err == nil {
		return key128{0, n}, true
	}
	n, ok := new(big.Int).SetString(text, 10)
	if !ok || n.Sign() < 0 || n.BitLen() > 128 {
		return key128{}, false
	}
	var b [16]byte
	n.FillBytes(b[:])
	return key128{binary.BigEndian.Uint64(b[:]), binary.BigEndian.Uint64(b[8:])}, true
}

// compact sorts if needed, drops duplicate marks (last row wins) and merges neighbouring
// ranges that hold the same record.
func compact[T comparable](marks []T, ids []uint32, compare func(a, b T) int) ([]T, []uint32, int, bool) {
	unsorted := !slices.IsSortedFunc(marks, compare)
	if unsorted {
		type row struct {
			mark T
			id   uint32
		}
		rows := make([]row, len(marks))
		for i := range marks {
			rows[i] = row{marks[i], ids[i]}
		}
		slices.SortStableFunc(rows, func(a, b row) int { return compare(a.mark, b.mark) })
		for i, r := range rows {
			marks[i], ids[i] = r.mark, r.id
		}
	}
	kept, dupes := 0, 0
	for i := range marks {
		if i+1 < len(marks) && marks[i] == marks[i+1] {
			dupes++
		} else if kept == 0 || ids[kept-1] != ids[i] {
			marks[kept], ids[kept] = marks[i], ids[i]
			kept++
		}
	}
	return marks[:kept], ids[:kept], dupes, unsorted
}

// readLine reads one line of any length into buf, after what buf already holds.
func readLine(r *bufio.Reader, buf []byte) ([]byte, error) {
	for {
		part, err := r.ReadSlice('\n')
		buf = append(buf, part...)
		if !errors.Is(err, bufio.ErrBufferFull) {
			if err == io.EOF && len(part) > 0 {
				err = nil
			}
			return buf, err
		}
	}
}

// Build converts the CSV feed (.csv or .csv.gz) into a .wxgeo file. The output replaces
// dst in one step, so running readers keep the old file.
func Build(src, dst string) (BuildStats, error) {
	var stats BuildStats
	fail := func(format string, args ...any) (BuildStats, error) {
		return BuildStats{}, fmt.Errorf("%s: %w", src, fmt.Errorf(format, args...))
	}
	f, err := os.Open(src)
	if err != nil {
		return stats, err
	}
	defer f.Close()
	in := bufio.NewReaderSize(f, 1<<20)
	if strings.HasSuffix(src, ".gz") {
		gz, err := gzip.NewReader(in)
		if err != nil {
			return fail("%w", err)
		}
		in = bufio.NewReaderSize(gz, 1<<20)
	}

	line, err := readLine(in, nil)
	if err != nil && err != io.EOF {
		return fail("%w", err)
	}
	columns, _ := splitCSV(bytes.TrimPrefix(line, []byte("\xef\xbb\xbf")))
	if len(columns) == 0 || columns[0] != "mark" {
		return fail("expected first column 'mark', got %q", columns[:min(1, len(columns))])
	}

	// 32-bit marks until the first one that does not fit, then 128-bit.
	var marks4 []uint32
	var marks6 []key128
	var ids []uint32
	recs := records{offsets: []uint64{0}, slots: make([]uint32, 1<<16), seed: maphash.MakeSeed()}
	for lineNo := 2; ; lineNo++ {
		line, err = readLine(in, line[:0])
		if err == io.EOF {
			break
		}
		// A quoted field may contain a newline: keep joining until the quotes balance.
		for err == nil && bytes.Count(line, []byte{'"'})%2 == 1 {
			line, err = readLine(in, line)
			if err == io.EOF {
				return fail("unterminated quote near line %d", lineNo)
			}
			lineNo++
		}
		if err != nil {
			return fail("%w", err)
		}
		line = bytes.TrimRight(line, "\r\n")
		if len(line) == 0 {
			continue
		}
		text, tail, _ := bytes.Cut(line, []byte{','})
		mark, ok := parseMark(string(text))
		if !ok {
			return fail("line %d: bad mark %q", lineNo, text[:min(40, len(text))])
		}
		if marks6 == nil && (mark.hi != 0 || mark.lo > math.MaxUint32) {
			marks6 = make([]key128, len(marks4), len(marks4)+1024)
			for i, m := range marks4 {
				marks6[i].lo = uint64(m)
			}
			marks4 = nil
		}
		if marks6 != nil {
			marks6 = append(marks6, mark)
		} else {
			marks4 = append(marks4, uint32(mark.lo))
		}
		ids = append(ids, recs.id(tail))
	}
	if len(ids) == 0 {
		return fail("no data rows")
	}

	stats.Rows, stats.Records = len(ids), recs.count()
	dtype, width := "<u4", 4
	if marks6 != nil {
		dtype, width = "|S16", 16
		marks6, ids, stats.DuplicateMarks, stats.WasUnsorted = compact(marks6, ids, compare128)
	} else {
		marks4, ids, stats.DuplicateMarks, stats.WasUnsorted = compact(marks4, ids, cmp.Compare[uint32])
	}
	stats.Ranges = len(ids)

	idsPos := align64(len(ids) * width)
	offsetsPos := idsPos + align64(len(ids)*4)
	blobPos := offsetsPos + align64(len(recs.offsets)*8)
	meta, err := json.Marshal(metadata{
		Columns: append([]string{}, columns[1:]...),
		Layout: map[string]section{
			"marks":   {Dtype: dtype, Count: len(ids)},
			"ids":     {Dtype: "<u4", Count: len(ids), Pos: idsPos},
			"offsets": {Dtype: "<u8", Count: len(recs.offsets), Pos: offsetsPos},
			"blob":    {Pos: blobPos, Size: len(recs.blob)},
		},
		SourceRows: stats.Rows,
		Built:      time.Now().Unix(),
	})
	if err != nil {
		return BuildStats{}, err
	}

	tmp := fmt.Sprintf("%s.tmp%d", dst, os.Getpid())
	out, err := os.Create(tmp)
	if err != nil {
		return BuildStats{}, err
	}
	w := bufio.NewWriterSize(out, 1<<20) // remembers the first error until Flush
	pad := func(n int) { w.Write(make([]byte, align64(n)-n)) }
	var b [16]byte
	w.WriteString(magic)
	w.Write(binary.LittleEndian.AppendUint32(nil, uint32(len(meta))))
	w.Write(meta)
	pad(12 + len(meta))
	for _, m := range marks4 {
		binary.LittleEndian.PutUint32(b[:], m)
		w.Write(b[:4])
	}
	for _, m := range marks6 {
		binary.BigEndian.PutUint64(b[:], m.hi)
		binary.BigEndian.PutUint64(b[8:], m.lo)
		w.Write(b[:])
	}
	pad(len(ids) * width)
	for _, id := range ids {
		binary.LittleEndian.PutUint32(b[:], id)
		w.Write(b[:4])
	}
	pad(len(ids) * 4)
	for _, offset := range recs.offsets {
		binary.LittleEndian.PutUint64(b[:], offset)
		w.Write(b[:8])
	}
	pad(len(recs.offsets) * 8)
	w.Write(recs.blob)

	err = w.Flush()
	if err == nil {
		err = out.Sync()
	}
	if err == nil {
		stats.FileSize, err = out.Seek(0, io.SeekEnd)
	}
	err = errors.Join(err, out.Close())
	if err == nil {
		err = os.Rename(tmp, dst)
	}
	if err != nil {
		_ = os.Remove(tmp)
		return BuildStats{}, err
	}
	return stats, nil
}
