# Fast IP geolocation lookups: Go

Converts the WhoisXML API IP Geolocation CSV into one compact file, then looks up IPv4 and IPv6
addresses against it. Works as a command-line tool and as a package.

Requires Go 1.23 or newer. It uses only the standard library. The code is in [`golang/`](golang).

## Quick start

```
cd golang
go build ./cmd/geoip_fast
```

This creates `geoip_fast` in the current directory:

```
# 1. Convert the feed (repeat for each new release; .csv.gz also works)
./geoip_fast build geoip.csv geoip.wxgeo

# 2a. Look up a few addresses (JSON output)
./geoip_fast lookup geoip.wxgeo 8.8.8.8

# 2b. Look up a file with one IP per line; writes a CSV with the location columns added
./geoip_fast bulk geoip.wxgeo ips.txt results.csv

# IPv6: the same commands, with a file built from the IPv6 feed
./geoip_fast build geoip_v6.csv geoip_v6.wxgeo
./geoip_fast lookup geoip_v6.wxgeo 2001:4860:4860::8888
```

`bulk` accepts `-` for stdin or stdout, and the input can mix IPv4 and IPv6. Output keeps the input
order, one row per line; addresses that are invalid or not in the feed get empty columns. It uses
every CPU core unless you limit it, for example `bulk -j 1 ...`.

## Use it from Go

Point your own module at your copy of the `golang` directory:

```
go mod edit -replace github.com/whois-api-llc/ProfessionalServices/scripts/geoip/similar2mmdb/golang=../similar2mmdb/golang
go mod tidy
```

```go
package main

import (
	"encoding/binary"
	"fmt"
	"log"
	"net/netip"

	wxgeo "github.com/whois-api-llc/ProfessionalServices/scripts/geoip/similar2mmdb/golang"
)

func main() {
	db, err := wxgeo.Open("geoip.wxgeo")
	if err != nil {
		log.Fatal(err)
	}
	defer db.Close()

	// One address as text: nil if it is invalid or not in the feed
	if geo := db.Lookup("8.8.8.8"); geo != nil {
		fmt.Println("8.8.8.8 is in", geo.Get("city"), geo.Get("country"))
		for _, f := range geo {
			fmt.Printf("  %s: %s\n", f.Name, f.Value)
		}
	}

	// Many addresses: results are in the same order as the input
	ips := []netip.Addr{netip.MustParseAddr("8.8.8.8"), netip.MustParseAddr("1.1.1.1")}
	for i, id := range db.FindMany(ips) {
		fmt.Println(ips[i], db.Record(id)) // Record is nil if not found
	}

	// Many IPv4 addresses already held as integers (fastest)
	ints := []uint32{134744072, 16843009}
	for i, id := range db.FindManyV4(ints) {
		ip := netip.AddrFrom4([4]byte(binary.BigEndian.AppendUint32(nil, ints[i])))
		fmt.Println(ip, db.Record(id))
	}

	// IPv6, using a file built from the IPv6 feed
	db6, err := wxgeo.Open("geoip_v6.wxgeo")
	if err != nil {
		log.Fatal(err)
	}
	defer db6.Close()
	fmt.Println(db6.Lookup("2001:4860:4860::8888"))
}
```

For large batches use `FindMany` or `FindManyV4` rather than calling `Find` in a loop: they are
about three times faster. One `DB` can be used by many goroutines at once; call `Close` only when
all of them have finished.

## How it works

Each feed row has a `mark`: the first IP address of a range, written as an integer. The range ends
just before the next row's mark. So the row for an address is the one with the **last mark that is
not greater than it**, which a binary search finds in about 25 steps for 26 million rows.
[README.md](README.md) explains this with a worked example.

The `.wxgeo` file is **the same for the Python, Rust and Go versions**. Build it with any one of
them and read it with the others.

## Things to know

- **IPv6 needs the IPv6 feed.** A file built from the IPv4-only feed finds nothing for IPv6.
  The IPv6 feed covers both kinds of address.
- **Record ids are not IP addresses.** The find functions return a small number that points to a
  location; pass it to `Record()` to get the data. Ids are only valid for the file they came from.
- **Address format:** short and full IPv6 spellings both work. Brackets and prefix lengths such as
  `/64` do not. `::ffff:1.2.3.4` is treated as 1.2.3.4.
- **Duplicate marks:** the last row wins. **Unsorted feeds** are sorted, with a note.
- **Updating while in use** is safe on Linux and macOS: `build` replaces the file in one step, and
  running programs keep the old data until they open it again.
- **Do not edit or truncate a `.wxgeo` file that a program has open.** It is memory-mapped, so the
  program could crash. Use `Build`, which replaces the file safely.
- **Windows:** the file is read fully into memory instead of being memory-mapped, so opening takes
  longer and uses RAM equal to the file size.

## Performance

Measured on a 2-core 2.1 GHz Xeon with a **synthetic** 26-million-row, 2.5 GB IPv4 feed
(3.2 million distinct locations). Results on the real feed will vary.

| Step | Result |
|---|---|
| Build | 20 s, 1.7 GB RAM |
| Open | under 1 ms |
| `bulk`, 10 million IPs, file to file | 4.6 s on 2 cores, 8.1 s on 1 |
| `FindManyV4`, 1 goroutine | about 7 million/s |
| `FindV4Int` in a loop, 1 goroutine | about 2 million/s |
| `Lookup` with all columns, 1 goroutine | about 200,000/s |

## Tests

```
cd golang
go test ./...
```
