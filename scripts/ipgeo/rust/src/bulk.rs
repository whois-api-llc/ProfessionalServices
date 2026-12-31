use std::io::{self, Read, Write};
use std::thread;

use crate::{parse_ip, GeoDb};

const CHUNK: usize = 4 << 20; // input bytes handed to each thread at a time

/// Read whole lines, about `CHUNK` bytes of them. `rest` carries a partial line over.
fn read_chunk(input: &mut impl Read, rest: &mut Vec<u8>) -> io::Result<Vec<u8>> {
    let mut chunk = std::mem::take(rest);
    loop {
        let got = input.by_ref().take(CHUNK as u64).read_to_end(&mut chunk)?;
        if got == 0 {
            return Ok(chunk); // end of input: whatever is left is the last line
        }
        if let Some(end) = chunk.iter().rposition(|b| *b == b'\n') {
            *rest = chunk.split_off(end + 1);
            return Ok(chunk);
        }
    }
}

fn process(db: &GeoDb, chunk: &[u8]) -> (Vec<u8>, u64, u64) {
    let mut out = Vec::with_capacity(chunk.len() * 7);
    let (mut total, mut missing) = (0, 0);
    let empty = vec![b','; db.columns().len().saturating_sub(1)];
    let lines: Vec<&[u8]> = chunk
        .strip_suffix(b"\n")
        .unwrap_or(chunk)
        .split(|b| *b == b'\n')
        .map(|line| line.trim_ascii())
        .collect();
    let ids = db.find_parsed(&lines.iter().map(|ip| parse_ip(ip)).collect::<Vec<_>>());
    for (ip, id) in lines.into_iter().zip(ids) {
        if ip.iter().any(|b| matches!(b, b',' | b'"')) {
            // Not an address, but keep the output valid CSV.
            out.push(b'"');
            for b in ip {
                out.extend_from_slice(if *b == b'"' { b"\"\"" } else { std::slice::from_ref(b) });
            }
            out.push(b'"');
        } else {
            out.extend_from_slice(ip);
        }
        out.push(b',');
        match id {
            Some(id) => out.extend_from_slice(db.raw(id)),
            None => {
                missing += 1;
                out.extend_from_slice(&empty);
            }
        }
        out.push(b'\n');
        total += 1;
    }
    (out, total, missing)
}

/// Append geolocation columns to each address (one per line), keeping the input order.
/// Returns `(total, not found or invalid)`.
pub fn bulk(
    db: &GeoDb,
    mut input: impl Read,
    mut output: impl Write,
    threads: usize,
) -> io::Result<(u64, u64)> {
    writeln!(output, "ip,{}", db.columns().join(","))?;
    let (mut total, mut missing, mut rest) = (0, 0, Vec::new());
    loop {
        let mut chunks = Vec::new();
        for _ in 0..threads.max(1) {
            let chunk = read_chunk(&mut input, &mut rest)?;
            if chunk.is_empty() {
                break;
            }
            chunks.push(chunk);
        }
        if chunks.is_empty() {
            output.flush()?;
            return Ok((total, missing));
        }
        let results: Vec<_> = thread::scope(|s| {
            let workers: Vec<_> =
                chunks.iter().map(|chunk| s.spawn(move || process(db, chunk))).collect();
            workers.into_iter().map(|w| w.join().expect("worker panicked")).collect()
        });
        for (text, n, not_found) in results {
            output.write_all(&text)?;
            total += n;
            missing += not_found;
        }
    }
}
