// Command geoip_fast does fast IP lookups against the WhoisXML API IP Geolocation CSV feed.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"

	wxgeo "github.com/whois-api-llc/ProfessionalServices/scripts/geoip/similar2mmdb/golang"
)

const usage = `Fast IP lookups against the WhoisXML API IP Geolocation CSV feed.

  geoip_fast build  <feed.csv[.gz]> <db.wxgeo>
  geoip_fast lookup <db.wxgeo> <ip>...
  geoip_fast bulk   [-j workers] <db.wxgeo> <ips.txt|-> <out.csv|->`

func main() {
	args := os.Args[1:]
	workers := runtime.GOMAXPROCS(0)
	if len(args) == 6 && args[0] == "bulk" && args[1] == "-j" {
		n, err := strconv.Atoi(args[2])
		if err != nil {
			args = nil
		} else {
			workers = max(1, n)
			args = append([]string{"bulk"}, args[3:]...)
		}
	}
	var err error
	switch {
	case len(args) == 3 && args[0] == "build":
		err = build(args[1], args[2])
	case len(args) >= 3 && args[0] == "lookup":
		err = lookup(args[1], args[2:])
	case len(args) == 4 && args[0] == "bulk":
		err = bulk(args[1], args[2], args[3], workers)
	default:
		fmt.Fprintln(os.Stderr, usage)
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func build(src, dst string) error {
	start := time.Now()
	s, err := wxgeo.Build(src, dst)
	if err != nil {
		return err
	}
	if s.WasUnsorted {
		fmt.Fprintln(os.Stderr, "note: feed was not sorted by mark; it was sorted")
	}
	fmt.Fprintf(os.Stderr, "%d rows -> %d ranges, %d distinct records, %d duplicate marks; %d MB in %.1fs\n",
		s.Rows, s.Ranges, s.Records, s.DuplicateMarks, s.FileSize/1_000_000, time.Since(start).Seconds())
	return nil
}

func quote(s string) string {
	var b strings.Builder
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	_ = e.Encode(s) // a string always encodes
	return strings.TrimSuffix(b.String(), "\n")
}

func lookup(path string, ips []string) error {
	db, err := wxgeo.Open(path)
	if err != nil {
		return err
	}
	defer db.Close()
	for _, ip := range ips {
		geo := "null"
		if rec := db.Lookup(ip); rec != nil {
			fields := make([]string, len(rec))
			for i, f := range rec {
				fields[i] = quote(f.Name) + ": " + quote(f.Value)
			}
			geo = "{" + strings.Join(fields, ", ") + "}"
		}
		if _, err := fmt.Printf("{\"ip\": %s, \"geo\": %s}\n", quote(ip), geo); err != nil {
			return err
		}
	}
	return nil
}

func bulk(path, inPath, outPath string, workers int) (err error) {
	start := time.Now()
	db, err := wxgeo.Open(path)
	if err != nil {
		return err
	}
	defer db.Close()
	var in io.Reader = os.Stdin
	if inPath != "-" {
		f, err := os.Open(inPath)
		if err != nil {
			return err
		}
		defer f.Close()
		in = f
	}
	out := os.Stdout
	if outPath != "-" {
		if out, err = os.Create(outPath); err != nil {
			return err
		}
	}
	total, missing, err := db.Bulk(in, out, workers)
	if outPath != "-" {
		if closeErr := out.Close(); err == nil {
			err = closeErr
		}
	}
	if err != nil {
		return err
	}
	secs := time.Since(start).Seconds()
	fmt.Fprintf(os.Stderr, "%d IPs in %.1fs (%.0f/s), %d not found or invalid\n",
		total, secs, float64(total)/secs, missing)
	return nil
}
