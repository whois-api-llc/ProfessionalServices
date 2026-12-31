package wxgeo

import (
	"bytes"
	"io"
	"net/netip"
	"strings"
	"sync"
)

const chunkSize = 4 << 20 // input bytes handed to each goroutine at a time

// readChunk reads whole lines, about chunkSize bytes of them. rest is a partial line
// carried over from the previous call.
func readChunk(in io.Reader, rest []byte) (chunk, newRest []byte, err error) {
	chunk = rest
	for {
		buf := make([]byte, len(chunk)+chunkSize)
		have := copy(buf, chunk)
		n, err := io.ReadFull(in, buf[have:])
		chunk = buf[:have+n]
		if err == io.EOF || err == io.ErrUnexpectedEOF {
			return chunk, nil, nil // whatever is left ends with the last line
		}
		if err != nil {
			return nil, nil, err
		}
		if end := bytes.LastIndexByte(chunk, '\n'); end >= 0 {
			return chunk[:end+1], bytes.Clone(chunk[end+1:]), nil
		}
	}
}

type result struct {
	text           []byte
	total, missing int
}

func (db *DB) process(chunk []byte) (r result) {
	empty := strings.Repeat(",", max(0, len(db.columns)-1))
	r.text = make([]byte, 0, len(chunk)*7)
	var lines [][]byte
	var addrs []netip.Addr
	for len(chunk) > 0 {
		var line []byte
		line, chunk, _ = bytes.Cut(chunk, []byte{'\n'})
		line = bytes.TrimSpace(line)
		addr, _ := netip.ParseAddr(string(line)) // invalid text gives the zero Addr
		lines = append(lines, line)
		addrs = append(addrs, addr)
	}
	ids := db.FindMany(addrs)
	for i, ip := range lines {
		if bytes.ContainsAny(ip, `,"`) {
			r.text = append(r.text, csvField(ip)...) // not an address, but keep the CSV valid
		} else {
			r.text = append(r.text, ip...)
		}
		r.text = append(r.text, ',')
		id := ids[i]
		if id == NotFound {
			r.missing++
			r.text = append(r.text, empty...)
		} else {
			r.text = append(r.text, db.Raw(id)...)
		}
		r.text = append(r.text, '\n')
		r.total++
	}
	return r
}

// Bulk appends geolocation columns to each address (one per line), keeping the input
// order. missing counts addresses that are invalid or not in the feed.
func (db *DB) Bulk(in io.Reader, out io.Writer, workers int) (total, missing int, err error) {
	if _, err = io.WriteString(out, "ip,"+strings.Join(db.columns, ",")+"\n"); err != nil {
		return 0, 0, err
	}
	var rest []byte
	for {
		results := make([]result, max(1, workers))
		var wg sync.WaitGroup
		started := 0
		for i := range results {
			var chunk []byte
			if chunk, rest, err = readChunk(in, rest); err != nil {
				wg.Wait()
				return total, missing, err
			}
			if len(chunk) == 0 {
				break
			}
			started++
			wg.Add(1)
			go func() {
				defer wg.Done()
				results[i] = db.process(chunk)
			}()
		}
		wg.Wait()
		if started == 0 {
			return total, missing, nil
		}
		for _, r := range results[:started] {
			if _, err = out.Write(r.text); err != nil {
				return total, missing, err
			}
			total += r.total
			missing += r.missing
		}
	}
}
