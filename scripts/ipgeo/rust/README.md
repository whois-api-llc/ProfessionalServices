# Fast IP geolocation lookups: Rust

Converts the WhoisXML API IP Geolocation CSV into one compact file, then looks up IPv4 and IPv6
addresses against it. Works as a command-line tool and as a library.

Requires Rust 1.88 or newer. The code is in [`rust/`](rust).

## Quick start

```
cd rust
cargo build --release
```

This creates `target/release/geoip_fast`:

```
# 1. Convert the feed (repeat for each new release; .csv.gz also works)
./target/release/geoip_fast build geoip.csv geoip.wxgeo

# 2a. Look up a few addresses (JSON output)
./target/release/geoip_fast lookup geoip.wxgeo 8.8.8.8

# 2b. Look up a file with one IP per line; writes a CSV with the location columns added
./target/release/geoip_fast bulk geoip.wxgeo ips.txt results.csv

# IPv6: the same commands, with a file built from the IPv6 feed
./target/release/geoip_fast build geoip_v6.csv geoip_v6.wxgeo
./target/release/geoip_fast lookup geoip_v6.wxgeo 2001:4860:4860::8888
```

`bulk` accepts `-` for stdin or stdout, and the input can mix IPv4 and IPv6. Output keeps the input
order, one row per line; addresses that are invalid or not in the feed get empty columns. It uses
every CPU core unless you limit it, for example `bulk -j 1 ...`.

## Use it from Rust

Add the crate to your `Cargo.toml`, with the path to your copy:

```toml
[dependencies]
geoip_fast = { path = "../similar2mmdb/rust" }
```

```rust
use std::net::{IpAddr, Ipv4Addr};
use geoip_fast::GeoDb;

fn main() -> std::io::Result<()> {
    let db = GeoDb::open("geoip.wxgeo")?;

    // One address as text: None if it is invalid or not in the feed
    if let Some(geo) = db.lookup("8.8.8.8") {
        println!("8.8.8.8 is in {}, {}", geo.get("city").unwrap(), geo.get("country").unwrap());
        for (column, value) in geo.iter() {
            println!("  {column}: {value}");
        }
    }

    // Many addresses: results are in the same order as the input
    let ips: Vec<IpAddr> = ["8.8.8.8", "1.1.1.1"].iter().map(|s| s.parse().unwrap()).collect();
    for (ip, id) in ips.iter().zip(db.find_many(&ips)) {
        println!("{ip} {:?}", id.map(|id| db.record(id)));
    }

    // Many IPv4 addresses already held as integers (fastest)
    let ints = [134744072, 16843009];
    for (n, id) in ints.iter().zip(db.find_many_v4(&ints)) {
        println!("{} {:?}", Ipv4Addr::from(*n), id.map(|id| db.record(id)));
    }

    // IPv6, using a file built from the IPv6 feed
    let db6 = GeoDb::open("geoip_v6.wxgeo")?;
    println!("{:?}", db6.lookup("2001:4860:4860::8888"));
    Ok(())
}
```

For large batches use `find_many` or `find_many_v4` rather than calling `find` in a loop: they are
about six times faster. One `GeoDb` can be shared between threads (for example in an `Arc`).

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
  location; pass it to `record()` to get the data. Ids are only valid for the file they came from.
- **Address format:** short and full IPv6 spellings both work. Brackets and prefix lengths such as
  `/64` do not. `::ffff:1.2.3.4` is treated as 1.2.3.4.
- **Duplicate marks:** the last row wins. **Unsorted feeds** are sorted, with a note.
- **Updating while in use** is safe on Linux and macOS: `build` replaces the file in one step, and
  running programs keep the old data until they open it again.
- **Do not edit or truncate a `.wxgeo` file that a program has open.** It is memory-mapped, so the
  program could crash. Use `build`, which replaces the file safely.

## Performance

Measured on a 2-core 2.1 GHz Xeon with a **synthetic** 26-million-row, 2.5 GB IPv4 feed
(3.2 million distinct locations). Results on the real feed will vary.

| Step | Result |
|---|---|
| Build | 27 s, 0.7 GB RAM |
| Open | under 1 ms |
| `bulk`, 10 million IPs, file to file | 3.0 s on 2 cores, 4.4 s on 1 |
| `find_many_v4`, 1 thread | about 13 million/s |
| `find_v4_int` in a loop, 1 thread | about 2 million/s |
| `lookup` with all columns, 1 thread | about 500,000/s |

## Tests

```
cd rust
cargo test
```
