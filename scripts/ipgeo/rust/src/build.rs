use std::collections::hash_map::RandomState;
use std::fs::{self, File};
use std::hash::BuildHasher;
use std::io::{self, BufRead, BufReader, BufWriter, Read, Write};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use flate2::read::MultiGzDecoder;

use crate::{align64, bad, split_csv, MAGIC};

/// What [`build`] did.
#[derive(Debug, Clone, PartialEq)]
pub struct BuildStats {
    pub rows: usize,
    pub ranges: usize,
    pub records: usize,
    pub duplicate_marks: usize,
    pub was_unsorted: bool,
    pub file_size: u64,
}

/// Stores each distinct record once. A small hash table of record ids; the text itself
/// lives only in `blob`, which is written to the file as is.
struct Records {
    blob: Vec<u8>,
    offsets: Vec<u64>,
    slots: Vec<u32>, // 0 = empty, otherwise id + 1
    hasher: RandomState,
}

impl Records {
    fn new() -> Self {
        Records { blob: vec![], offsets: vec![0], slots: vec![0; 1 << 16], hasher: RandomState::new() }
    }

    fn len(&self) -> usize {
        self.offsets.len() - 1
    }

    fn get(&self, id: usize) -> &[u8] {
        &self.blob[self.offsets[id] as usize..self.offsets[id + 1] as usize]
    }

    fn slot(&self, text: &[u8]) -> usize {
        let mask = self.slots.len() - 1;
        let mut i = self.hasher.hash_one(text) as usize & mask;
        while self.slots[i] != 0 && self.get(self.slots[i] as usize - 1) != text {
            i = (i + 1) & mask;
        }
        i
    }

    fn id(&mut self, text: &[u8]) -> u32 {
        let mut i = self.slot(text);
        if self.slots[i] == 0 {
            if (self.len() + 1) * 2 > self.slots.len() {
                self.slots = vec![0; self.slots.len() * 2];
                for id in 0..self.len() {
                    let at = self.slot(self.get(id));
                    self.slots[at] = id as u32 + 1;
                }
                i = self.slot(text);
            }
            self.blob.extend_from_slice(text);
            self.offsets.push(self.blob.len() as u64);
            self.slots[i] = self.len() as u32;
        }
        self.slots[i] - 1
    }
}

/// Sort if needed, drop duplicate marks (last row wins) and merge neighbouring
/// ranges that hold the same record. Returns `(duplicates, was_unsorted)`.
fn compact<T: Ord + Copy>(marks: &mut Vec<T>, ids: &mut Vec<u32>) -> (usize, bool) {
    let unsorted = !marks.is_sorted();
    if unsorted {
        let mut rows: Vec<(T, u32)> = marks.iter().copied().zip(ids.iter().copied()).collect();
        rows.sort_by_key(|r| r.0); // stable
        for (i, (mark, id)) in rows.into_iter().enumerate() {
            marks[i] = mark;
            ids[i] = id;
        }
    }
    let (mut kept, mut dupes) = (0, 0);
    for i in 0..marks.len() {
        if i + 1 < marks.len() && marks[i] == marks[i + 1] {
            dupes += 1;
        } else if kept == 0 || ids[kept - 1] != ids[i] {
            marks[kept] = marks[i];
            ids[kept] = ids[i];
            kept += 1;
        }
    }
    marks.truncate(kept);
    ids.truncate(kept);
    (dupes, unsorted)
}

/// Convert the CSV feed (`.csv` or `.csv.gz`) into a `.wxgeo` file.
///
/// The output replaces `dst` in one step, so running readers keep the old file.
pub fn build(src: impl AsRef<Path>, dst: impl AsRef<Path>) -> io::Result<BuildStats> {
    let (src, dst) = (src.as_ref(), dst.as_ref());
    let name = src.display();
    let file = BufReader::with_capacity(1 << 20, File::open(src)?);
    let mut input: Box<dyn BufRead> = if src.extension().is_some_and(|e| e == "gz") {
        let gz: Box<dyn Read> = Box::new(MultiGzDecoder::new(file));
        Box::new(BufReader::with_capacity(1 << 20, gz))
    } else {
        Box::new(file)
    };

    let mut line = Vec::new();
    input.read_until(b'\n', &mut line)?;
    let header = line.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&line).trim_ascii_end();
    let columns = split_csv(header);
    if columns[0] != "mark" {
        return Err(bad(format!("{name}: expected first column 'mark', got {:?}", columns[0])));
    }

    // 32-bit marks until the first one that does not fit, then 128-bit.
    let mut marks4: Vec<u32> = vec![];
    let mut marks6: Option<Vec<u128>> = None;
    let mut ids: Vec<u32> = vec![];
    let mut records = Records::new();
    let mut line_no = 1;
    loop {
        line.clear();
        if input.read_until(b'\n', &mut line)? == 0 {
            break;
        }
        line_no += 1;
        // A quoted field may contain a newline: keep joining until the quotes balance.
        while line.iter().filter(|b| **b == b'"').count() % 2 == 1 {
            if input.read_until(b'\n', &mut line)? == 0 {
                return Err(bad(format!("{name}: unterminated quote near line {line_no}")));
            }
            line_no += 1;
        }
        while matches!(line.last(), Some(b'\n' | b'\r')) {
            line.pop();
        }
        if line.is_empty() {
            continue;
        }
        let comma = line.iter().position(|b| *b == b',').unwrap_or(line.len());
        let mark: u128 = std::str::from_utf8(&line[..comma])
            .ok()
            .and_then(|m| m.trim_matches('"').parse().ok())
            .ok_or_else(|| {
                let text = String::from_utf8_lossy(&line[..comma.min(40)]);
                bad(format!("{name}: line {line_no}: bad mark {text:?}"))
            })?;
        match (&mut marks6, u32::try_from(mark)) {
            (Some(marks), _) => marks.push(mark),
            (None, Ok(small)) => marks4.push(small),
            (None, Err(_)) => {
                let mut wide: Vec<u128> = marks4.iter().map(|m| u128::from(*m)).collect();
                wide.push(mark);
                marks4 = vec![];
                marks6 = Some(wide);
            }
        }
        ids.push(records.id(line.get(comma + 1..).unwrap_or(b"")));
    }
    let rows = ids.len();
    if rows == 0 {
        return Err(bad(format!("{name}: no data rows")));
    }

    let (duplicate_marks, was_unsorted) = match &mut marks6 {
        Some(marks) => compact(marks, &mut ids),
        None => compact(&mut marks4, &mut ids),
    };
    let ranges = ids.len();

    let (dtype, width) = if marks6.is_some() { ("|S16", 16) } else { ("<u4", 4) };
    let ids_pos = align64(ranges * width);
    let offsets_pos = ids_pos + align64(ranges * 4);
    let blob_pos = offsets_pos + align64(records.offsets.len() * 8);
    let built = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs());
    let meta = serde_json::json!({
        "columns": columns[1..],
        "layout": {
            "marks": {"dtype": dtype, "count": ranges, "pos": 0},
            "ids": {"dtype": "<u4", "count": ranges, "pos": ids_pos},
            "offsets": {"dtype": "<u8", "count": records.offsets.len(), "pos": offsets_pos},
            "blob": {"pos": blob_pos, "size": records.blob.len()},
        },
        "source_rows": rows,
        "built": built,
    })
    .to_string();

    let mut tmp = dst.as_os_str().to_owned();
    tmp.push(format!(".tmp{}", std::process::id()));
    let write = || -> io::Result<u64> {
        let mut out = BufWriter::with_capacity(1 << 20, File::create(&tmp)?);
        let pad = |out: &mut BufWriter<File>, n: usize| out.write_all(&[0; 64][..align64(n) - n]);
        out.write_all(&MAGIC)?;
        out.write_all(&(meta.len() as u32).to_le_bytes())?;
        out.write_all(meta.as_bytes())?;
        pad(&mut out, 12 + meta.len())?;
        match &marks6 {
            Some(marks) => marks.iter().try_for_each(|m| out.write_all(&m.to_be_bytes()))?,
            None => marks4.iter().try_for_each(|m| out.write_all(&m.to_le_bytes()))?,
        }
        pad(&mut out, ranges * width)?;
        ids.iter().try_for_each(|n| out.write_all(&n.to_le_bytes()))?;
        pad(&mut out, ranges * 4)?;
        records.offsets.iter().try_for_each(|n| out.write_all(&n.to_le_bytes()))?;
        pad(&mut out, records.offsets.len() * 8)?;
        out.write_all(&records.blob)?;
        let file = out.into_inner()?;
        file.sync_all()?;
        let size = file.metadata()?.len();
        drop(file);
        fs::rename(&tmp, dst)?;
        Ok(size)
    };
    let file_size = write().inspect_err(|_| {
        let _ = fs::remove_file(&tmp);
    })?;
    Ok(BuildStats { rows, ranges, records: records.len(), duplicate_marks, was_unsorted, file_size })
}
