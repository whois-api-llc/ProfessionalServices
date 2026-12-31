use std::fs::File;
use std::io::{self, Read, Write};
use std::process::ExitCode;
use std::time::Instant;

use geoip_fast::{build, bulk, GeoDb};

const USAGE: &str = "\
Fast IP lookups against the WhoisXML API IP Geolocation CSV feed.

  geoip_fast build  <feed.csv[.gz]> <db.wxgeo>
  geoip_fast lookup <db.wxgeo> <ip>...
  geoip_fast bulk   [-j threads] <db.wxgeo> <ips.txt|-> <out.csv|->";

fn json(text: &str) -> String {
    serde_json::Value::from(text).to_string()
}

fn run(args: &[&str]) -> io::Result<bool> {
    let start = Instant::now();
    match args {
        ["build", src, dst] => {
            let s = build(src, dst)?;
            if s.was_unsorted {
                eprintln!("note: feed was not sorted by mark; it was sorted");
            }
            eprintln!(
                "{} rows -> {} ranges, {} distinct records, {} duplicate marks; {} MB in {:.1}s",
                s.rows, s.ranges, s.records, s.duplicate_marks,
                s.file_size / 1_000_000, start.elapsed().as_secs_f64()
            );
        }
        ["lookup", db, ips @ ..] if !ips.is_empty() => {
            let db = GeoDb::open(db)?;
            let mut out = io::stdout().lock();
            for ip in ips {
                let geo = db.lookup(ip).map_or("null".to_string(), |r| {
                    let fields: Vec<_> =
                        r.iter().map(|(k, v)| format!("{}: {}", json(k), json(v))).collect();
                    format!("{{{}}}", fields.join(", "))
                });
                writeln!(out, "{{\"ip\": {}, \"geo\": {geo}}}", json(ip))?;
            }
        }
        ["bulk", "-j", n, rest @ ..] if rest.len() == 3 => {
            let Ok(threads) = n.parse::<usize>() else { return Ok(false) };
            run_bulk(rest, threads.max(1))?;
        }
        ["bulk", rest @ ..] if rest.len() == 3 => {
            run_bulk(rest, std::thread::available_parallelism().map_or(1, |n| n.get()))?;
        }
        _ => return Ok(false),
    }
    Ok(true)
}

fn run_bulk(args: &[&str], threads: usize) -> io::Result<()> {
    let start = Instant::now();
    let db = GeoDb::open(args[0])?;
    let input: Box<dyn Read> =
        if args[1] == "-" { Box::new(io::stdin()) } else { Box::new(File::open(args[1])?) };
    let output: Box<dyn Write> =
        if args[2] == "-" { Box::new(io::stdout()) } else { Box::new(File::create(args[2])?) };
    let (total, missing) = bulk(&db, input, output, threads)?;
    let secs = start.elapsed().as_secs_f64();
    eprintln!(
        "{total} IPs in {secs:.1}s ({:.0}/s), {missing} not found or invalid",
        total as f64 / secs
    );
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args.iter().map(String::as_str).collect::<Vec<_>>()) {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => {
            eprintln!("{USAGE}");
            ExitCode::from(2)
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::FAILURE
        }
    }
}
