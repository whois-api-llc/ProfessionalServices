#!/usr/bin/env python3
"""Bulk WHOIS lookup using WhoisXML API. Python 3.8+, standard library only.
   (C) WHOISXMLAPI.COM 2026, 2027 
   Provided AS-IS by WHOIS API, Inc. - Professional Services 

Usage:
    export WXA_API_KEY=your_key
    python3 bulk_whois.py domains.txt
    python3 bulk_whois.py domains.txt -o results.csv

    # Pick up an already submitted job (no new credits spent):
    python3 bulk_whois.py --request-id REQUEST_ID -o results.csv

Input is one domain per line. Blank lines and # comments are ignored.
Cost is 1 credit per domain.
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


class ApiError(Exception):
    """A failure to report to the user."""


class UncertainSubmit(ApiError):
    """The submission failed in a way that may still have created a job."""


class Transient(Exception):
    """A failure worth retrying: timeout, dropped connection, 429 or 5xx."""


def log(message):
    print(message, file=sys.stderr, flush=True)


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
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return consume(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(500).decode("utf-8", "replace").strip()
        except (OSError, http.client.HTTPException):
            detail = ""
        message = f"{endpoint}: HTTP {exc.code} {detail or exc.reason}"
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


def wait_until_done(api_key, request_id, interval, max_wait, timeout):
    deadline = time.monotonic() + max_wait
    payload = {
        "apiKey": api_key,
        "requestId": request_id,
        "maxRecords": 1,
        "startIndex": 1,
        "outputFormat": "JSON",
    }
    while True:
        raw = post("getRecords", payload, timeout, lambda response: response.read())
        data = parse_json("getRecords", raw)
        try:
            left = int(data["recordsLeft"])
            total = int(data.get("totalRecords") or 0)
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(f"getRecords: unexpected response: {str(data)[:500]}") from exc
        log(f"Processed {total - left} of {total}")
        # A total of 0 means the job has not been populated yet.
        if left == 0 and total > 0:
            return
        if time.monotonic() >= deadline:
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


def count_rows(path):
    csv.field_size_limit(2**31 - 1)  # raw WHOIS text can be very long
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        return max(sum(1 for row in csv.reader(handle) if row) - 1, 0)


def main():
    parser = argparse.ArgumentParser(description="Bulk WHOIS lookup using WhoisXML API")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("domains_file", nargs="?", help="text file, one domain per line")
    source.add_argument("--request-id", help="resume an already submitted job")
    parser.add_argument("-o", "--output", help="output CSV (default: whois_REQUESTID.csv)")
    parser.add_argument("--interval", type=float, default=10, help="seconds between status checks (default: 10)")
    parser.add_argument("--max-wait", type=float, default=86400, help="seconds to wait for the job (default: 86400)")
    parser.add_argument("--timeout", type=float, default=300,
                        help="seconds a connection may stall before it counts as failed (default: 300)")
    args = parser.parse_args()
    if args.timeout <= 0 or args.max_wait < 0:
        parser.error("--timeout must be above 0 and --max-wait must not be negative")
    args.interval = max(args.interval, 1)

    api_key = os.environ.get("WXA_API_KEY", "").strip()
    if not api_key:
        log("Error: the WXA_API_KEY environment variable is not set")
        return 2

    request_id = args.request_id
    submitted = None
    submitting = False
    try:
        check_writable(args.output or "whois_results.csv")
        if not request_id:
            domains = read_domains(args.domains_file)
            if not domains:
                raise ApiError(f"no domains found in {args.domains_file}")
            if len(domains) > MAX_DOMAINS:
                raise ApiError(f"{len(domains)} domains exceeds the limit of {MAX_DOMAINS} per request")
            submitted = len(domains)
            log(f"Submitting {submitted} unique domains ({submitted} credits)")
            submitting = True
            request_id = submit(api_key, domains, args.timeout)
            submitting = False
            log(f"Request ID: {request_id}")

        output = args.output or f"whois_{request_id}.csv"
        wait_until_done(api_key, request_id, args.interval, args.max_wait, args.timeout)
        download(api_key, request_id, output, args.timeout)
        try:
            rows = count_rows(output)
        except csv.Error as exc:
            log(f"Saved {output}, but could not count its rows: {exc}")
            return 0
        log(f"Saved {rows} rows to {output}")
        if submitted is not None and rows != submitted:
            log(f"Warning: submitted {submitted} domains but the CSV has {rows} rows")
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
