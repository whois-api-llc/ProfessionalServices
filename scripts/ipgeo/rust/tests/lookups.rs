use std::fs;
use std::io::Write;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU32, Ordering};

use geoip_fast::{build, bulk, BuildStats, GeoDb};

const HEADER: &str =
    "mark,isp,connectionType,country,region,city,lat,lng,postalCode,timezone,geonameId\n";

struct Dir(PathBuf);
impl Drop for Dir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn dir() -> Dir {
    static N: AtomicU32 = AtomicU32::new(0);
    let n = N.fetch_add(1, Ordering::Relaxed);
    let d = std::env::temp_dir().join(format!("wxgeo-test-{}-{n}", std::process::id()));
    fs::create_dir_all(&d).unwrap();
    Dir(d)
}

fn make(rows: &[(u128, &str)], gz: bool) -> (GeoDb, BuildStats, Dir) {
    let d = dir();
    let mut csv = HEADER.to_string();
    for (mark, isp) in rows {
        csv += &format!("{mark},\"{isp}\",,US,R,C,1.0,2.0,1,-05:00,5\n");
    }
    let src = d.0.join(if gz { "f.csv.gz" } else { "f.csv" });
    if gz {
        let mut w = flate2::write::GzEncoder::new(fs::File::create(&src).unwrap(), Default::default());
        w.write_all(csv.as_bytes()).unwrap();
        w.finish().unwrap();
    } else {
        fs::write(&src, csv).unwrap();
    }
    let dst = d.0.join("f.wxgeo");
    let stats = build(&src, &dst).unwrap();
    (GeoDb::open(&dst).unwrap(), stats, d)
}

fn isp(db: &GeoDb, ip: &str) -> Option<String> {
    db.lookup(ip).map(|r| r.get("isp").unwrap().to_string())
}

fn check(db: &GeoDb, cases: &[(&str, Option<&str>)]) {
    let ips: Vec<IpAddr> = cases.iter().filter_map(|c| c.0.parse().ok()).collect();
    let one_by_one: Vec<_> = ips.iter().map(|ip| db.find(*ip)).collect();
    assert_eq!(db.find_many(&ips), one_by_one);
    for (ip, want) in cases {
        assert_eq!(isp(db, ip).as_deref(), *want, "{ip}");
    }
}

#[test]
fn boundaries_and_last_row() {
    let (db, ..) = make(&[(16777216, "A, Inc."), (16777472, "Bé"), (16778240, "C")], false);
    check(&db, &[
        ("0.255.255.255", None), ("1.0.0.0", Some("A, Inc.")), ("1.0.0.255", Some("A, Inc.")),
        ("1.0.1.0", Some("Bé")), ("1.0.3.255", Some("Bé")), ("1.0.4.0", Some("C")),
        ("255.255.255.255", Some("C")), ("nope", None), ("1.2.3", None), ("", None),
        ("01.0.0.1", None), ("2001:db8::1", None), ("::1", None), ("::ffff:1.0.1.7", Some("Bé")),
    ]);
}

#[test]
fn mixed_feed() {
    let v6 = u128::from("2001:db8::".parse::<Ipv6Addr>().unwrap());
    let (db, ..) = make(&[(0, "v4"), (16777216, "v4b"), (v6, "v6")], false);
    check(&db, &[
        ("0.0.0.0", Some("v4")), ("9.9.9.9", Some("v4b")), ("2001:db8::1", Some("v6")),
        ("2001:db8::1%eth0", Some("v6")), ("ffff::", Some("v6")), ("::1", None),
        ("2001:db7::", None),
    ]);
}

#[test]
fn unsorted_duplicates_merge_gzip() {
    let (db, s, _d) = make(&[(300, "C"), (100, "old"), (100, "A"), (200, "A")], true);
    assert_eq!((s.rows, s.ranges, s.duplicate_marks, s.was_unsorted), (4, 2, 1, true));
    check(&db, &[("0.0.0.99", None), ("0.0.0.250", Some("A")), ("0.0.1.44", Some("C"))]);
}

#[test]
fn quotes_and_newlines_in_fields() {
    let (db, ..) = make(&[(0, "two\nlines"), (10, "say \"\"hi\"\"")], false);
    check(&db, &[("0.0.0.1", Some("two\nlines")), ("0.0.0.10", Some("say \"hi\""))]);
}

#[test]
fn bad_input_is_an_error() {
    let d = dir();
    let (src, dst) = (d.0.join("f.csv"), d.0.join("f.wxgeo"));
    for text in ["", "ip,isp\n1,x\n", HEADER, "mark,isp\nx,y\n", "mark,isp\n-1,y\n", "mark,isp\n1,\"y\n"] {
        fs::write(&src, text).unwrap();
        assert!(build(&src, &dst).is_err(), "{text:?}");
        assert!(!dst.exists());
    }
    assert!(GeoDb::open(&src).is_err());
    fs::write(&src, "mark,isp\n1,y\n").unwrap();
    build(&src, &dst).unwrap();
    let bytes = fs::read(&dst).unwrap();
    for cut in [4, 11, 40, bytes.len() - 1] {
        fs::write(&src, &bytes[..cut]).unwrap();
        assert!(GeoDb::open(&src).is_err(), "truncated to {cut}");
    }
}

#[test]
fn bulk_keeps_order_and_rows() {
    let (db, ..) = make(&[(16777216, "A, Inc.")], false);
    let mut out = vec![];
    let input = "1.0.0.1\r\njunk\n\na,b\n1.0.0.2";
    assert_eq!(bulk(&db, input.as_bytes(), &mut out, 3).unwrap(), (5, 3));
    let tail = "\"A, Inc.\",,US,R,C,1.0,2.0,1,-05:00,5";
    let want = format!(
        "ip,{}1.0.0.1,{tail}\njunk,,,,,,,,,,\n,,,,,,,,,,\n\"a,b\",,,,,,,,,,\n1.0.0.2,{tail}\n",
        &HEADER[5..]
    );
    assert_eq!(String::from_utf8(out).unwrap(), want);
}

/// Random feeds compared with a plain linear definition of the answer.
#[test]
fn matches_reference() {
    let mut state = 7u64;
    let mut rnd = move || {
        // splitmix64
        state = state.wrapping_add(0x9e3779b97f4a7c15);
        let mut z = state;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z ^ (z >> 31)
    };
    for (base, bits) in [(0u128, 32), (0, 8), (1 << 125, 40), (1 << 125, 124)] {
        let mut value = || base + ((u128::from(rnd()) << 64 | u128::from(rnd())) & ((1 << bits) - 1));
        let mut rows: Vec<(u128, String)> =
            (0..3000).map(|i| (value(), format!("n{}", i % 200))).collect();
        rows.sort_by_key(|r| r.0);
        let borrowed: Vec<_> = rows.iter().map(|(m, s)| (*m, s.as_str())).collect();
        let (db, ..) = make(&borrowed, false);
        let mut queries: Vec<u128> = (0..5000).map(|_| value()).collect();
        for (m, _) in &rows {
            queries.extend([m.saturating_sub(1).max(base), *m, m + 1]);
        }
        let mut asked = vec![];
        for q in queries {
            let ip = match u32::try_from(q) {
                Ok(n) => IpAddr::V4(Ipv4Addr::from(n)),
                Err(_) if base == 0 => continue,
                Err(_) => IpAddr::V6(Ipv6Addr::from(q)),
            };
            let want = rows.partition_point(|r| r.0 <= q).checked_sub(1).map(|i| rows[i].1.clone());
            assert_eq!(isp(&db, &ip.to_string()), want, "{ip}");
            asked.push(ip);
        }
        let one_by_one: Vec<_> = asked.iter().map(|ip| db.find(*ip)).collect();
        assert_eq!(db.find_many(&asked), one_by_one);
        let ints: Vec<u32> = (0..5000).map(|_| value() as u32).collect();
        let one_by_one: Vec<_> = ints.iter().map(|n| db.find_v4_int(*n)).collect();
        assert_eq!(db.find_many_v4(&ints), one_by_one);
    }
}
