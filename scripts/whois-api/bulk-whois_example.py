#!/usr/bin/env python3
"""Bulk WHOIS lookup using WhoisXML API. Python 3.8+, standard library only.

Usage:
    export WXA_API_KEY=your_key
    python3 bulk_whois.py domains.txt
    python3 bulk_whois.py domains.txt -o results.csv

    # Pick up an already submitted job (no new credits spent):
    python3 bulk_whois.py --request-id REQUEST_ID domains.txt -o results.csv

    # Skip waiting and save whatever a stuck job has finished:
    python3 bulk_whois.py --request-id REQUEST_ID domains.txt -o results.csv --download-now

Input is one domain per line. Blank lines and # comments are ignored.
Cost is 1 credit per domain.

Exit codes: 0 complete, 1 failed, 2 bad arguments or no key,
3 saved but the job was unfinished or not checked, 130 interrupted.
"""

import argparse
import csv
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_URL = "https://www.whoisxmlapi.com/BulkWhoisLookup/bulkServices"
MAX_DOMAINS = 500_000  # documented limit per request
RETRIES = 5
RETRY_WAIT = 35  # exceeding 5 requests/second triggers a 30-second ban


DEBUG = False
DEBUG_TAIL = 500  # records inspected at the end of a stalled job


class ApiError(Exception):
    """A failure to report to the user."""


class UncertainSubmit(ApiError):
    """The submission failed in a way that may still have created a job."""


class Transient(Exception):
    """A failure worth retrying: timeout, dropped connection, 429 or 5xx."""


def log(message):
    print(message, file=sys.stderr, flush=True)


def debug(message):
    if DEBUG:
        key = os.environ.get("WXA_API_KEY", "").strip()
        if key:
            message = message.replace(key, "[API KEY]")
        log(f"{time.strftime('%H:%M:%S')} DEBUG {message}")


def read_domains(path):
    """Read domains in file order, lowercased, with duplicates removed."""
    domains = {}
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            domain = line.split("#", 1)[0].strip().lower().rstrip(".")
            if domain:
                domains[domain] = None
    return list(domains)


def attempt_post(endpoint, payload, timeout, consume):
    """POST JSON once and return consume(response)."""
    request = urllib.request.Request(
        f"{BASE_URL}/{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    shown = {k: v for k, v in payload.items() if k not in ("apiKey", "domains")}
    debug(f"-> {endpoint} {shown}")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            debug(f"<- {endpoint} HTTP {response.status} after {time.monotonic() - started:.1f}s, "
                  f"type={response.headers.get('Content-Type')}, "
                  f"length={response.headers.get('Content-Length')}")
            return consume(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(500).decode("utf-8", "replace").strip()
        except (OSError, http.client.HTTPException):
            detail = ""
        waited = time.monotonic() - started
        message = f"{endpoint}: HTTP {exc.code} after {waited:.0f}s: {detail or exc.reason}"
        if exc.code in (408, 429) or exc.code >= 500:
            raise Transient(message) from exc
        raise ApiError(message) from exc
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise Transient(f"{endpoint}: no response for {timeout:g}s (timeout)") from exc
        raise Transient(f"{endpoint}: connection failed: {reason or type(exc).__name__}") from exc


def post(endpoint, payload, timeout, consume):
    """attempt_post with retries. Only for calls that are safe to repeat."""
    for attempt in range(RETRIES + 1):
        try:
            return attempt_post(endpoint, payload, timeout, consume)
        except Transient as exc:
            if attempt == RETRIES:
                raise ApiError(f"{exc}; gave up after {RETRIES + 1} attempts") from exc
            log(f"{exc}; retry {attempt + 1} of {RETRIES} in {RETRY_WAIT}s")
            time.sleep(RETRY_WAIT)


def parse_json(endpoint, raw):
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ApiError(f"{endpoint}: unexpected response: {raw[:500]!r}")
    return data


def submit(api_key, domains, timeout):
    # Never retried: if the reply is lost, the job may still have been created,
    # and resubmitting would spend the credits twice.
    payload = {"apiKey": api_key, "domains": domains, "outputFormat": "JSON"}
    try:
        raw = attempt_post("bulkWhois", payload, timeout, lambda response: response.read())
    except Transient as exc:
        raise UncertainSubmit(str(exc)) from exc
    data = parse_json("bulkWhois", raw)
    if not data.get("requestId"):
        raise ApiError(f"bulkWhois: no requestId in response: {str(data)[:500]}")
    return data["requestId"]


def get_records(api_key, request_id, start, count, timeout):
    payload = {
        "apiKey": api_key,
        "requestId": request_id,
        "maxRecords": count,
        "startIndex": start,
        "outputFormat": "JSON",
    }
    return parse_json("getRecords", post("getRecords", payload, timeout, lambda r: r.read()))


def summarize(record):
    keys = ("index", "domainName", "domainStatus", "whoisRecordStatus", "domainFetchedTime")
    return {key: record.get(key) for key in keys}


def debug_status(data):
    """Show everything in a status reply except the bulky WHOIS text."""
    if DEBUG:
        shown = {k: v for k, v in data.items() if k not in ("whoisRecords", "domainList", "domains")}
        no_data = data.get("domains") or []
        debug(f"status {shown}, no-data domains: {len(no_data)} {str(no_data[:5])[:300]}")


def inspect_tail(api_key, request_id, total, timeout):
    """Debug only: look for unfinished records at the end of a stalled job."""
    start = max(total - DEBUG_TAIL + 1, 1)
    debug(f"inspecting records {start} to {total} for unfinished ones")
    try:
        data = get_records(api_key, request_id, start, DEBUG_TAIL, timeout)
    except ApiError as exc:
        debug(f"inspection failed: {exc}")
        return
    records = [r for r in data.get("whoisRecords") or [] if isinstance(r, dict)]
    odd = [r for r in records if r.get("whoisRecordStatus") != 0]
    debug(f"{len(records)} records returned, {len(odd)} not marked processed "
          "(1/2 = incomplete or missing data, 3 = still processing)")
    for record in sorted(odd, key=lambda r: r.get("whoisRecordStatus") != 3)[:20]:
        debug(f"  {summarize(record)}")
    if records:
        debug(f"  last record returned: {summarize(records[-1])}")


def wait_until_done(api_key, request_id, interval, max_wait, stall_timeout, timeout):
    """Return how many records are unfinished: 0, or more if the job stalled."""
    deadline = time.monotonic() + max_wait
    previous = None
    changed = time.monotonic()
    while True:
        data = get_records(api_key, request_id, 1, 1, timeout)
        debug_status(data)
        try:
            left = int(data["recordsLeft"])
            total = int(data.get("totalRecords") or 0)
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(f"getRecords: unexpected response: {str(data)[:500]}") from exc
        now = time.monotonic()
        if (left, total) != previous:
            previous, changed = (left, total), now
        idle = now - changed
        note = f" (no change for {idle:.0f}s)" if idle >= 1 else ""
        log(f"{time.strftime('%H:%M:%S')} Processed {total - left} of {total}{note}")
        # A total of 0 means the job has not been populated yet.
        if left == 0 and total > 0:
            return 0
        if stall_timeout and 0 < left < total and idle >= stall_timeout:
            log(f"Stalled: {left} unfinished, no progress for {idle:.0f}s. Downloading what is finished.")
            if DEBUG:
                inspect_tail(api_key, request_id, total, timeout)
            return left
        if now >= deadline:
            raise ApiError(f"job not finished after {max_wait:g}s (--max-wait)")
        time.sleep(interval)


def download(api_key, request_id, output, timeout):
    """Download every record, including failed and no-data ones."""
    partial = output + ".part"

    def save(response):
        expected = response.headers.get("Content-Length")
        size = 0
        try:
            handle = open(partial, "wb")
        except OSError as exc:
            raise ApiError(f"cannot write {partial}: {exc}") from exc
        with handle:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                try:
                    handle.write(chunk)
                    handle.flush()
                except OSError as exc:  # disk full and similar: retrying won't help
                    raise ApiError(f"cannot write {partial}: {exc}") from exc
                size += len(chunk)
        if expected and size != int(expected):
            raise Transient(f"download: cut off at {size} of {expected} bytes")

    payload = {"apiKey": api_key, "requestId": request_id, "searchType": "all"}
    post("download", payload, timeout, save)

    with open(partial, "rb") as handle:
        start = handle.read(500).lstrip()
    if not start or start[:1] in (b"{", b"<"):
        raise ApiError(f"download: expected CSV, got: {start!r}")
    os.replace(partial, output)


def check_writable(path):
    """Fail before spending credits if the results could not be saved."""
    if os.path.isdir(path):
        raise ApiError(f"output path is a directory: {path}")
    probe = path + ".part"
    with open(probe, "wb"):
        pass
    os.remove(probe)


def ascii_name(domain):
    domain = domain.strip().lower().rstrip(".")
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain


def check_csv(path, domains):
    """Return (row count, submitted domains with no row or None if unknown)."""
    csv.field_size_limit(2**31 - 1)  # raw WHOIS text can be very long
    rows, seen = 0, set()
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        debug(f"CSV columns: {header}")
        names = [name.lower().replace("_", "").replace(" ", "") for name in header]
        column = names.index("domainname") if "domainname" in names else None
        for row in reader:
            if row:
                rows += 1
                if domains and column is not None and len(row) > column:
                    seen.add(ascii_name(row[column]))
    if not domains or column is None:
        return rows, None
    return rows, [d for d in domains if ascii_name(d) not in seen]


def report_csv(output, domains):
    try:
        rows, missing = check_csv(output, domains)
    except csv.Error as exc:
        log(f"Saved {output}, but could not check its rows: {exc}")
        return
    log(f"Saved {rows} rows to {output}")
    if domains and rows != len(domains):
        log(f"Warning: the input has {len(domains)} domains but the CSV has {rows} rows")
    if missing:
        path = output + ".missing.txt"
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(missing) + "\n")
        log(f"{len(missing)} submitted domains have no row, listed in {path}: "
            + ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else ""))


def main():
    parser = argparse.ArgumentParser(description="Bulk WHOIS lookup using WhoisXML API")
    parser.add_argument("domains_file", nargs="?",
                        help="text file, one domain per line; with --request-id it is only "
                             "used to list domains missing from the results")
    parser.add_argument("--request-id", help="resume an already submitted job (nothing is submitted)")
    parser.add_argument("--download-now", action="store_true",
                        help="with --request-id: skip status checks, save what is finished")
    parser.add_argument("--stall-timeout", type=float, default=600,
                        help="seconds without progress before saving what is finished; "
                             "0 waits until --max-wait (default: 600)")
    parser.add_argument("--debug", action="store_true",
                        help="show each API call and status reply, and inspect stalled jobs")
    parser.add_argument("-o", "--output", help="output CSV (default: whois_REQUESTID.csv)")
    parser.add_argument("--interval", type=float, default=10, help="seconds between status checks (default: 10)")
    parser.add_argument("--max-wait", type=float, default=86400, help="seconds to wait for the job (default: 86400)")
    parser.add_argument("--timeout", type=float, default=300,
                        help="seconds a connection may stall before it counts as failed (default: 300)")
    args = parser.parse_args()
    if not args.domains_file and not args.request_id:
        parser.error("give a domains file or --request-id")
    if args.download_now and not args.request_id:
        parser.error("--download-now needs --request-id")
    if args.timeout <= 0 or args.max_wait < 0 or args.stall_timeout < 0:
        parser.error("--timeout must be above 0; --max-wait and --stall-timeout must not be negative")
    global DEBUG
    DEBUG = args.debug
    args.interval = max(args.interval, 1)

    api_key = os.environ.get("WXA_API_KEY", "").strip()
    if not api_key:
        log("Error: the WXA_API_KEY environment variable is not set")
        return 2

    request_id = args.request_id
    domains = []
    submitting = False
    try:
        check_writable(args.output or "whois_results.csv")
        if args.domains_file:
            domains = read_domains(args.domains_file)
        if not request_id:
            if not domains:
                raise ApiError(f"no domains found in {args.domains_file}")
            if len(domains) > MAX_DOMAINS:
                raise ApiError(f"{len(domains)} domains exceeds the limit of {MAX_DOMAINS} per request")
            log(f"Submitting {len(domains)} unique domains ({len(domains)} credits)")
            submitting = True
            request_id = submit(api_key, domains, args.timeout)
            submitting = False
            log(f"Request ID: {request_id}")

        output = args.output or f"whois_{request_id}.csv"
        unfinished = 0
        if args.download_now:
            # No status check: on a stuck job that call can fail by itself.
            unfinished = None
            log("Requesting the download without checking job status; this can take a while")
        else:
            unfinished = wait_until_done(api_key, request_id, args.interval, args.max_wait,
                                         args.stall_timeout, args.timeout)
        download(api_key, request_id, output, args.timeout)
        report_csv(output, domains)
        if unfinished is None:
            log("Job status was not checked, so late records may be missing. To download again "
                f"later at no cost: --request-id {request_id}")
            return 3
        if unfinished:
            log(f"Incomplete: the job was not finished ({unfinished} left). To check again later "
                f"at no cost: --request-id {request_id}")
            return 3
        return 0
    except (ApiError, OSError, UnicodeDecodeError) as exc:
        log(f"Error: {exc}")
        submitting = isinstance(exc, UncertainSubmit)
        code = 1
    except KeyboardInterrupt:
        log("Interrupted")
        code = 130
    if request_id:
        log(f"Resume without spending more credits: --request-id {request_id}")
    elif submitting:
        log("The job may still have been created. Check your request list before "
            "running this again, or the credits could be spent twice.")
    return code


if __name__ == "__main__":
    sys.exit(main())
