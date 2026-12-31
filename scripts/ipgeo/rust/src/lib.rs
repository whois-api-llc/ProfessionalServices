//! Fast IP lookups against the WhoisXML API IP Geolocation CSV feed.
//!
//! [`build`] converts the CSV into a `.wxgeo` file; [`GeoDb`] looks addresses up in it.
//! The file format is shared with the Python and Go versions. See README-rust.md.

mod build;
mod bulk;

pub use build::{build, BuildStats};
pub use bulk::bulk;

use std::fs::File;
use std::io;
use std::net::{IpAddr, Ipv6Addr};
use std::ops::Range;
use std::path::Path;

use memmap2::Mmap;

pub(crate) const MAGIC: [u8; 8] = *b"WXGEO\0\0\x01"; // last byte = format version

pub(crate) fn bad(msg: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg.into())
}

pub(crate) fn align64(n: usize) -> usize {
    n.div_ceil(64) * 64
}

/// Read-only, memory-mapped database. Opening is instant at any size, and one
/// `GeoDb` can be shared between threads.
pub struct GeoDb {
    map: Mmap,
    columns: Vec<String>,
    marks: Range<usize>,
    ids: Range<usize>,
    offsets: Range<usize>,
    blob: Range<usize>,
    len: usize,
    v4_only: bool,
    /// Position of the first real IPv6 range, so IPv6 never matches an IPv4 row.
    first_v6: usize,
}

/// One location: the feed's columns (except `mark`) and their values.
#[derive(Clone, PartialEq)]
pub struct Record<'a> {
    columns: &'a [String],
    values: Vec<String>,
}

impl Record<'_> {
    /// Value of a column such as `"country"`, or `None` if there is no such column.
    pub fn get(&self, column: &str) -> Option<&str> {
        let i = self.columns.iter().position(|c| c == column)?;
        self.values.get(i).map(String::as_str)
    }

    /// `(column, value)` pairs in feed order.
    pub fn iter(&self) -> impl Iterator<Item = (&str, &str)> {
        self.columns.iter().map(String::as_str).zip(self.values.iter().map(String::as_str))
    }
}

impl std::fmt::Debug for Record<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_map().entries(self.iter()).finish()
    }
}

impl GeoDb {
    pub fn open(path: impl AsRef<Path>) -> io::Result<Self> {
        let path = path.as_ref();
        let file = File::open(path)?;
        // SAFETY: the map is read-only, and `build` replaces files by renaming a new one
        // into place, never by editing them. Do not truncate a .wxgeo file that is in use.
        let map = unsafe { Mmap::map(&file)? };
        let corrupt = || bad(format!("{}: damaged wxgeo file", path.display()));
        if map.len() < 12 || map[..8] != MAGIC {
            return Err(bad(format!(
                "{} is not a wxgeo file; create one with 'build'",
                path.display()
            )));
        }
        let meta_len = u32::from_le_bytes(map[8..12].try_into().unwrap()) as usize;
        let meta: serde_json::Value =
            serde_json::from_slice(map.get(12..12 + meta_len).ok_or_else(corrupt)?)
                .map_err(|_| corrupt())?;
        let start = align64(12 + meta_len);
        let num = |section: &str, key: &str| -> io::Result<usize> {
            meta["layout"][section][key].as_u64().map(|n| n as usize).ok_or_else(corrupt)
        };
        let range = |section: &str, bytes: Option<usize>| -> io::Result<Range<usize>> {
            let from = start.checked_add(num(section, "pos")?).ok_or_else(corrupt)?;
            let to = bytes.and_then(|b| from.checked_add(b)).ok_or_else(corrupt)?;
            if to > map.len() { Err(corrupt()) } else { Ok(from..to) }
        };
        let v4_only = match meta["layout"]["marks"]["dtype"].as_str() {
            Some("<u4") => true,
            Some("|S16") => false,
            _ => return Err(corrupt()),
        };
        let len = num("marks", "count")?;
        if num("ids", "count")? != len {
            return Err(corrupt());
        }
        let marks = range("marks", len.checked_mul(if v4_only { 4 } else { 16 }))?;
        let ids = range("ids", len.checked_mul(4))?;
        let offsets = range("offsets", num("offsets", "count")?.checked_mul(8))?;
        let blob = range("blob", Some(num("blob", "size")?))?;
        let columns = meta["columns"]
            .as_array()
            .ok_or_else(corrupt)?
            .iter()
            .map(|c| c.as_str().map(str::to_owned).ok_or_else(corrupt))
            .collect::<io::Result<_>>()?;

        let mut db = GeoDb { map, columns, marks, ids, offsets, blob, len, v4_only, first_v6: len };
        if !v4_only {
            db.first_v6 = db.upper_bound((1 << 32) - 1);
        }
        Ok(db)
    }

    /// Column names, without `mark`.
    pub fn columns(&self) -> &[String] {
        &self.columns
    }

    #[inline]
    fn mark(&self, i: usize) -> u128 {
        if self.v4_only {
            let at = self.marks.start + i * 4;
            u32::from_le_bytes(self.map[at..at + 4].try_into().unwrap()).into()
        } else {
            let at = self.marks.start + i * 16;
            u128::from_be_bytes(self.map[at..at + 16].try_into().unwrap())
        }
    }

    /// Number of marks that are not greater than `key`.
    fn upper_bound(&self, key: u128) -> usize {
        let (mut lo, mut hi) = (0, self.len);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            if self.mark(mid) <= key { lo = mid + 1 } else { hi = mid }
        }
        lo
    }

    fn id_at(&self, i: usize) -> u32 {
        let at = self.ids.start + i * 4;
        u32::from_le_bytes(self.map[at..at + 4].try_into().unwrap())
    }

    /// Record id for an IPv4 address held as an integer (8.8.8.8 = 134744072).
    pub fn find_v4_int(&self, ip: u32) -> Option<u32> {
        let i = if self.v4_only {
            // Same search as `upper_bound`, on 32-bit values and without unpredictable branches.
            let marks = &self.map[self.marks.clone()];
            let (mut base, mut size) = (0usize, self.len);
            while size > 1 {
                let half = size / 2;
                let at = (base + half) * 4;
                let mark = u32::from_le_bytes(marks[at..at + 4].try_into().unwrap());
                base = std::hint::select_unpredictable(mark <= ip, base + half, base);
                size -= half;
            }
            if self.len == 0 || self.mark(base) > ip.into() { 0 } else { base + 1 }
        } else {
            self.upper_bound(ip.into())
        };
        i.checked_sub(1).map(|i| self.id_at(i))
    }

    fn find_v6(&self, ip: Ipv6Addr) -> Option<u32> {
        if self.v4_only {
            return None;
        }
        let i = self.upper_bound(ip.into());
        (i > self.first_v6).then(|| self.id_at(i - 1))
    }

    /// Record id for an address, or `None` if the feed does not cover it.
    pub fn find(&self, ip: IpAddr) -> Option<u32> {
        match ip {
            IpAddr::V4(v4) => self.find_v4_int(v4.into()),
            // ::ffff:1.2.3.4 is an IPv4 address
            IpAddr::V6(v6) => match v6.to_ipv4_mapped() {
                Some(v4) => self.find_v4_int(v4.into()),
                None => self.find_v6(v6),
            },
        }
    }

    /// Record ids for many addresses, in input order. Much faster than calling `find` in a
    /// loop: the addresses are sorted first, so memory is read in order.
    pub fn find_many(&self, ips: &[IpAddr]) -> Vec<Option<u32>> {
        let some: Vec<_> = ips.iter().copied().map(Some).collect();
        self.find_parsed(&some)
    }

    /// Like [`GeoDb::find_many`], for IPv4 addresses held as integers.
    pub fn find_many_v4(&self, ips: &[u32]) -> Vec<Option<u32>> {
        let mut out = vec![None; ips.len()];
        let mut keys: Vec<_> = ips.iter().enumerate().map(|(i, ip)| (*ip, i)).collect();
        self.sweep(&mut keys, 0, &mut out);
        out
    }

    /// `None` entries (text that is not an address) stay `None`.
    pub(crate) fn find_parsed(&self, ips: &[Option<IpAddr>]) -> Vec<Option<u32>> {
        let mut out = vec![None; ips.len()];
        let (mut v4, mut v6) = (Vec::with_capacity(ips.len()), Vec::new());
        for (i, ip) in ips.iter().enumerate() {
            match ip.map(|ip| ip.to_canonical()) {
                Some(IpAddr::V4(ip)) => v4.push((u32::from(ip), i)),
                Some(IpAddr::V6(ip)) => v6.push((u128::from(ip), i)),
                None => {}
            }
        }
        self.sweep(&mut v4, 0, &mut out);
        if !self.v4_only {
            self.sweep(&mut v6, self.first_v6, &mut out);
        }
        out
    }

    /// Sort `(address, index)` pairs and find them in one pass from `first` onwards.
    fn sweep<K: Copy + Ord + Into<u128>>(
        &self,
        keys: &mut [(K, usize)],
        first: usize,
        out: &mut [Option<u32>],
    ) {
        keys.sort_unstable();
        let mut lo = first; // all marks before `lo` are not greater than the current key
        for &(key, i) in keys.iter() {
            let key = key.into();
            // Step forward in growing strides, then binary search the last stride.
            let mut step = 1;
            let mut hi = lo;
            while hi < self.len && self.mark(hi) <= key {
                lo = hi + 1;
                hi = (lo + step).min(self.len);
                step *= 2;
            }
            while lo < hi {
                let mid = lo + (hi - lo) / 2;
                if self.mark(mid) <= key { lo = mid + 1 } else { hi = mid }
            }
            if lo > first {
                out[i] = Some(self.id_at(lo - 1));
            }
        }
    }

    /// The original CSV text of a record (everything after `mark`).
    ///
    /// Panics if `id` did not come from this database.
    pub fn raw(&self, id: u32) -> &[u8] {
        let offset = |i: usize| {
            let at = i * 8;
            let table = &self.map[self.offsets.clone()];
            u64::from_le_bytes(table[at..at + 8].try_into().unwrap()) as usize
        };
        &self.map[self.blob.clone()][offset(id as usize)..offset(id as usize + 1)]
    }

    /// The location for a record id returned by one of the `find` functions.
    pub fn record(&self, id: u32) -> Record<'_> {
        Record { columns: &self.columns, values: split_csv(self.raw(id)) }
    }

    /// Look up an address given as text. `None` if it is invalid or not in the feed.
    pub fn lookup(&self, ip: &str) -> Option<Record<'_>> {
        self.find(parse_ip(ip.as_bytes())?).map(|id| self.record(id))
    }
}

/// Parse an address, accepting (and ignoring) an IPv6 zone such as `%eth0`.
pub(crate) fn parse_ip(text: &[u8]) -> Option<IpAddr> {
    let text = std::str::from_utf8(text).ok()?;
    match text.split_once('%') {
        None => text.parse().ok(),
        Some((ip, zone)) if !zone.is_empty() => ip.parse().ok().map(IpAddr::V6),
        Some(_) => None,
    }
}

/// Split one CSV record into fields.
pub(crate) fn split_csv(line: &[u8]) -> Vec<String> {
    let (mut fields, mut field, mut quoted) = (Vec::new(), Vec::new(), false);
    let mut bytes = line.iter().copied().peekable();
    let text = |f: &mut Vec<u8>| String::from_utf8_lossy(&std::mem::take(f)).into_owned();
    while let Some(b) = bytes.next() {
        match b {
            b'"' if quoted && bytes.peek() == Some(&b'"') => {
                field.push(b'"');
                bytes.next();
            }
            b'"' => quoted = !quoted,
            b',' if !quoted => fields.push(text(&mut field)),
            _ => field.push(b),
        }
    }
    fields.push(text(&mut field));
    fields
}
