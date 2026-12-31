# Fast IP geolocation lookups from the CSV feed

`geoip_fast.py` converts the WhoisXML API IP Geolocation CSV into one compact file, then looks up IPv4 and IPv6 addresses against it: one at a time, or millions per second in bulk.

Requires Python 3.10+ and `pip install numpy`.

There are also [Rust](README-rust.md) and [Go](README-golang.md) versions in each directory. All three use the same commands and the same `.wxgeo` file, so a file built by one can be read by the others.

## Quick start

```
# 1. Convert the feed (repeat for each new release; .csv.gz also works)
python3 geoip_fast.py build geoip.csv geoip.wxgeo

# 2a. Look up a few addresses (JSON output)
python3 geoip_fast.py lookup geoip.wxgeo 8.8.8.8

# 2b. Look up a file with one IP per line; writes a CSV with the location columns added
python3 geoip_fast.py bulk geoip.wxgeo ips.txt results.csv
```

`bulk` accepts `-` for stdin or stdout. Invalid addresses, and addresses the feed does not cover,
get empty columns, so the output always has one row per input line.

### IPv6

IPv6 uses the same commands, but the file must be built from the **IPv6 feed**. A file built from the
IPv4-only feed returns `null` for every IPv6 address.

```
python3 geoip_fast.py build geoip_v6.csv geoip_v6.wxgeo
python3 geoip_fast.py lookup geoip_v6.wxgeo 2001:4860:4860::8888
```

Short and full spellings of an address both work (`2001:4860:4860::8888` or
`2001:4860:4860:0000:0000:0000:0000:8888`). Leave out brackets and prefix lengths such as `/64`.
For `bulk`, the input file can mix IPv4 and IPv6 addresses.

## How it works

Each row in the feed has a `mark`: the first IP address of a range, written as an integer.
A range ends just before the next row's mark.

| mark     | first IP | last IP   | location  |
|----------|----------|-----------|-----------|
| 16777216 | 1.0.0.0  | 1.0.0.255 | Australia |
| 16777472 | 1.0.1.0  | 1.0.3.255 | China     |
| 16778240 | 1.0.4.0  | ...       | ...       |

To find 1.0.2.9 (16777737), find the **last mark that is not greater than it**: 16777472, China.
Because the marks are sorted, a binary search does this in about 25 steps for 26 million rows.
The ranges never overlap, so no interval tree is needed.

Three things make it fast:

1. **Compact data.** Marks are stored as plain 4-byte integers (16 bytes for IPv6), and each distinct
   location is stored once, however many ranges share it.
2. **No load step.** The file is memory-mapped: the operating system reads only the parts that are
   used, and several processes share one copy in memory.
3. **Sorted batches.** Bulk lookups sort the addresses first, so memory is read in order.

## Use it from Python

```python
import ipaddress
import numpy as np
from geoip_fast import GeoDB

db = GeoDB("geoip.wxgeo")

# One address: returns a dict, or None if not found
print(db.lookup("8.8.8.8"))

# Many addresses as text
ips = ["8.8.8.8", "1.1.1.1"]
for ip, rec_id in zip(ips, db.find(ips)):
    print(ip, db.record(rec_id))

# Many IPv4 addresses already held as integers (fastest)
ints = np.array([134744072, 16843009], dtype=np.uint32)
for n, rec_id in zip(ints, db.find_v4_ints(ints)):
    print(ipaddress.IPv4Address(int(n)), db.record(rec_id))
```

`find` and `find_v4_ints` return **record ids, not IP addresses**. There is one id per input, in the
same order, and -1 means not found. Pass an id to `db.record()` to get the location.

IPv6 works the same way, using a file built from the IPv6 feed:

```python
db6 = GeoDB("geoip_v6.wxgeo")

db6.lookup("2001:4860:4860::8888")                         # dict, or None if not found
ids = db6.find(["2001:4860:4860::8888", "2606:4700::1111"])  # many at once
```

For many addresses, call `find` or `find_v4_ints` once with the whole batch. Calling `lookup` in a
loop is far slower.

## Things to know

- **IPv4 and IPv6 in one feed** work in one file. An IPv6 address never matches an IPv4 row, and
  `::ffff:1.2.3.4` is treated as 1.2.3.4.
- **The last row** covers everything up to the end of its address space.
- **Duplicate marks:** the last row wins. **Unsorted feeds** are sorted, with a note.
- **Updating while in use** is safe on Linux and macOS: `build` replaces the file in one step.
  Running programs keep the old data until they open the file again.
- `.wxgeo` is this script's own format, not MMDB. If you need a file for tools that read MMDB
  (nginx, Logstash, Wireshark), generate a real one with MaxMind's `mmdbwriter`.

## Performance

Measured in one process on a 2.1 GHz Xeon with a **synthetic** 26-million-row, 2.5 GB IPv4 feed
(3.2 million distinct locations). Results on the real feed will vary.

| Step                                   | Result                       |
|----------------------------------------|------------------------------|
| Build                                  | 37 s, 1.4 GB RAM, 521 MB file |
| Open                                   | under 1 ms                   |
| `bulk`, 10 million IPs, file to file   | 14 s, 0.8 GB RAM             |
| `find`, strings                        | about 3 million/s            |
| `find_v4_ints`                         | about 7 million/s            |
| `lookup`, one at a time                | about 80,000/s               |

## Tests

```
python3 -m unittest test_geoip_fast -v
```
