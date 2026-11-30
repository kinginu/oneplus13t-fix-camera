#!/usr/bin/env python3
"""Query the OPlus component OTA service for the newest OnePlus 13T builds.

Subcommands:
  query     walk the OTA chain for both devices and print one JSON document
  resolve   turn a catalog downloadCheck URL into a verified CDN URL
  table     render a query result as a Markdown table
  selftest  offline checks of the pure helpers
"""

import argparse
import base64
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEVICES = {
    "oos": dict(
        label="OOS (CPH2723, IN)",
        prefix="CPH2723",
        host="component-ota-in.allawnos.com",
        model="CPH2723IN",
        carrier="00011011",
        lang="en-IN",
        seed_env="OTA_SEED_OOS",
        default_seed="CPH2723_11.F.12_2120_202610210153",
    ),
    "cos": dict(
        label="COS (PKX110, CN)",
        prefix="PKX110",
        host="component-ota-cn.allawntech.com",
        model="PKX110",
        carrier="10010111",
        lang="zh-CN",
        seed_env="OTA_SEED_COS",
        default_seed="PKX110_11.F.16_2160_202610102102",
    ),
}

# Header modes tried at each hop, first 200 wins.
MODES = ("taste", "client_auto", "manual")
# Response codes that mean "nothing newer for this mode".
END_CODES = ("2004", "304")
RATE_LIMIT_CODE = "308"
DOWNLOAD_USER_ID = "oplus-ota|16001011"
VERSION_RE = re.compile(r"^(CPH2723|PKX110)_\d+(\.\d+){3}$")
# Characters the CDN URL may contain; update_module.yml expands it inside a double-quoted shell string.
SAFE_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!&'()*+,;=%-]+$")
HTTP_TIMEOUT = 30


class OtaError(Exception):
    pass


class RateLimited(OtaError):
    pass


def normalize_version(name):
    """'CPH2723_17.0.1.201(EX01)' -> 'CPH2723_17.0.1.201'; raises ValueError if malformed."""
    if not isinstance(name, str):
        raise ValueError(f"version name is not a string: {name!r}")
    stripped = re.sub(r"\([^()]*\)\s*$", "", name.strip()).strip()
    if not VERSION_RE.match(stripped):
        raise ValueError(f"unexpected version name: {name!r}")
    return stripped


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def aes_ctr(data, key, iv):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    enc = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
    return enc.update(data) + enc.finalize()


def http_post(url, headers, body):
    req = urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read().decode("utf-8", "replace")


class Client:
    """One client per run: a random deviceId, cached certs, per-host query spacing."""

    def __init__(self, sleep):
        self.sleep = sleep
        self.device_id = os.urandom(32).hex()
        self.certs = {}
        self.last_query = {}
        self.query_count = {}

    def cert(self, host):
        if host not in self.certs:
            from cryptography import x509

            txt = http_post(
                f"https://{host}/crypto/cert/upgrade",
                {"Content-Type": "application/json; charset=utf-8"},
                '{"biz":"ota"}',
            )
            data = json.loads(txt)["data"]
            cert = x509.load_pem_x509_certificate(data["cert4Encrypt"].encode())
            self.certs[host] = (cert.public_key(), int(data["version"]))
        return self.certs[host]

    def wait_turn(self, host):
        last = self.last_query.get(host)
        if last is not None:
            delay = self.sleep - (time.monotonic() - last)
            if delay > 0:
                time.sleep(delay)
        self.last_query[host] = time.monotonic()
        self.query_count[host] = self.query_count.get(host, 0) + 1

    def update_query(self, dev, ota_version, mode, security_patch):
        """POST /update/v6 once; returns (responseCode as str, decrypted body or None, errMsg)."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        host = dev["host"]
        pub, cert_ver = self.cert(host)
        key, iv = os.urandom(16), os.urandom(16)
        protected = base64.b64encode(
            pub.encrypt(
                key,
                padding.OAEP(mgf=padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
            )
        ).decode()
        now = int(time.time() * 1000)
        body = {
            "components": [], "mode": 0, "time": now, "isSuportPki": False, "isRooted": "0",
            "isLocked": False, "type": "1", "registrationId": "", "securityPatch": security_patch,
            "securityPatchVendor": "", "strategyVersion": "9", "customizeName": "",
            "customizeType": "", "supportDLTaste": "1",
            "cota": {"cotaVersion": "", "cotaVersionName": "", "buildType": "user"},
            "opex": {"check": False},
            "sota": {"sotaProtocolVersion": "2", "sotaProtocolVersionNew": ["apk", "opex", "rus", "apex"],
                     "sotaVersion": "new", "otaUpdateTime": -1, "updateViaReboot": 2,
                     "frameworkVer": "10", "supportLightH": "1"},
            "otaAppVersion": 0, "deviceId": self.device_id, "duid": "", "h5LinkVersion": 7,
            "canUpgVer": "svt",
            "cacheVersion": {"id": "", "otaVersion": "", "checkOtaVersionTime": -1,
                             "sotaVersion": "", "checkSotaVersionTime": -1, "tasteSotaVersion": ""},
        }
        envelope = json.dumps({
            "cipher": base64.b64encode(aes_ctr(json.dumps(body).encode(), key, iv)).decode(),
            "iv": base64.b64encode(iv).decode(),
        })
        cipher_info = json.dumps({"ota": {
            "protectedKey": protected,
            "version": (now + 24 * 3600000) * 10000,
            "certVersion": cert_ver,
        }})
        headers = {
            "language": dev["lang"], "newLanguage": dev["lang"], "romVersion": "unknown",
            "androidVersion": "unknown", "colorOSVersion": "unknown", "infVersion": "1",
            "otaVersion": ota_version, "model": dev["model"], "mode": mode,
            "nvCarrier": dev["carrier"], "pipelineKey": "ALLNET", "operator": "ALLNET",
            "companyId": "", "rsaVersion": "3", "version": "3",
            "deviceId": self.device_id, "x-otci-deviceId": self.device_id,
            "x-otci-cipherInfo": cipher_info,
            "Content-Type": "application/json; charset=utf-8",
        }
        self.wait_turn(host)
        root = json.loads(http_post(f"https://{host}/update/v6", headers, json.dumps({"params": envelope})))
        code = str(root.get("responseCode"))
        err = root.get("errMsg")
        if code != "200":
            return code, None, err
        payload = root["body"]
        if isinstance(payload, str):
            enc = json.loads(payload)
            payload = json.loads(aes_ctr(base64.b64decode(enc["cipher"]), key, base64.b64decode(enc["iv"])))
        return code, payload, err


def iso_utc(ms):
    return datetime.datetime.fromtimestamp(int(ms) / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def describe(name, dev, body, mode, hops):
    """Extract the fields the workflows need from one decrypted catalog body."""
    version = normalize_version(body.get("versionName"))
    if not version.startswith(dev["prefix"] + "_"):
        raise OtaError(f"{name}: catalog returned {version}, expected a {dev['prefix']} build")
    packets = (body.get("components") or [{}])[0].get("componentPackets") or {}
    for field in ("size", "md5", "manualUrl"):
        if not packets.get(field):
            raise OtaError(f"{name}: componentPackets.{field} missing for {version}")
    return {
        "found": True,
        "version_name": body.get("versionName"),
        "version": version,
        "ota_version": body.get("realOtaVersion"),
        "security_patch": body.get("securityPatch") or "",
        "published": iso_utc(body["publishedTime"]) if body.get("publishedTime") else "",
        "size": int(packets["size"]),
        "md5": packets["md5"],
        "download_check_url": packets["manualUrl"],
        "changelog_url": (body.get("description") or {}).get("panelUrl") or "",
        "mode": mode,
        "hops": hops,
    }


def walk_chain(client, name, seed, max_hops):
    dev = DEVICES[name]
    current, patch, seen = seed, "", {seed}
    result = None
    for hop in range(1, max_hops + 1):
        hit = None
        for mode in MODES:
            code, body, err = client.update_query(dev, current, mode, patch)
            log(f"{name} hop {hop} {current} mode={mode} -> {code} {err or ''}".rstrip())
            if code == RATE_LIMIT_CODE:
                raise RateLimited(f"{dev['host']} answered responseCode 308 ({err}); stop querying and retry later")
            if code == "200":
                hit = (mode, body)
                break
            if code not in END_CODES:
                raise OtaError(f"{dev['host']} answered unexpected responseCode {code} ({err})")
        if hit is None:
            break
        mode, body = hit
        nxt = body.get("realOtaVersion")
        if not nxt or nxt in seen:
            log(f"{name}: chain loops back to {nxt}, stopping")
            break
        seen.add(nxt)
        result = describe(name, dev, body, mode, hop)
        current, patch = nxt, body.get("securityPatch") or ""
    else:
        log(f"{name}: hop cap {max_hops} reached, reporting the last hop")
    if result is None:
        result = {"found": False}
    result.update(device=name, label=dev["label"], seed=seed)
    return result


def cmd_query(args):
    client = Client(args.sleep)
    seeds = {"oos": args.oos_seed, "cos": args.cos_seed}
    doc = {"generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        for name in ("oos", "cos"):
            seed = seeds[name] or os.environ.get(DEVICES[name]["seed_env"]) or DEVICES[name]["default_seed"]
            doc[name] = walk_chain(client, name, seed, args.max_hops)
    except RateLimited as exc:
        log(f"ERROR: {exc}")
        return 3
    finally:
        log(f"update queries per host: {json.dumps(client.query_count)}")
    text = json.dumps(doc, indent=2, ensure_ascii=False)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_cdn(check_url, size, md5=None):
    """downloadCheck URL -> signed CDN URL, verified to serve a ZIP of the catalog size."""
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(check_url, headers={"userId": DOWNLOAD_USER_ID})
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            raise OtaError(f"downloadCheck answered HTTP {resp.status} instead of 302: {resp.read(200)!r}")
    except urllib.error.HTTPError as exc:
        if exc.code != 302:
            raise OtaError(f"downloadCheck answered HTTP {exc.code} instead of 302") from None
        location = exc.headers.get("Location")
    if not location:
        raise OtaError("downloadCheck 302 has no Location header")
    if not SAFE_URL_RE.match(location):
        raise OtaError("CDN URL contains characters that are unsafe to pass on")

    req = urllib.request.Request(location, headers={"Range": "bytes=0-3"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            status, head = resp.status, resp.read(4)
            content_range = resp.headers.get("Content-Range") or ""
            remote_md5 = resp.headers.get("x-amz-meta-filemd5") or resp.headers.get("x-oss-meta-filemd5")
    except urllib.error.HTTPError as exc:
        raise OtaError(f"CDN ranged GET answered HTTP {exc.code}") from None
    if status != 206:
        raise OtaError(f"CDN ranged GET answered HTTP {status} instead of 206")
    if head != b"PK\x03\x04":
        raise OtaError(f"CDN file does not start with a ZIP header: {head!r}")
    total = content_range.rpartition("/")[2]
    if not total.isdigit() or int(total) != int(size):
        raise OtaError(f"CDN size {content_range!r} does not match catalog size {size}")
    if md5 and remote_md5 and remote_md5.lower() != md5.lower():
        raise OtaError(f"CDN md5 {remote_md5} does not match catalog md5 {md5}")
    return location


def cmd_resolve(args):
    with open(args.json, encoding="utf-8") as fh:
        entry = json.load(fh)[args.device]
    if not entry.get("found"):
        log(f"ERROR: no {args.device} build in {args.json}")
        return 1
    url = resolve_cdn(entry["download_check_url"], entry["size"], entry.get("md5"))
    log(f"{args.device}: CDN URL verified (206, ZIP header, {entry['size']} bytes)")
    print(url)
    return 0


def md_cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_table(doc, notes=None):
    notes = notes or {}
    rows = [
        ("Version name", "version_name"), ("Version", "version"), ("OTA version", "ota_version"),
        ("Size (bytes)", "size"), ("MD5", "md5"), ("Published (UTC)", "published"),
        ("Security patch", "security_patch"), ("Changelog", "changelog_url"),
        ("downloadCheck URL", "download_check_url"), ("Found via", "mode"),
    ]
    names = ("oos", "cos")
    lines = ["| | " + " | ".join(md_cell(doc[n].get("label", n)) for n in names) + " |",
             "|---|" + "---|" * len(names)]
    for title, key in rows:
        cells = []
        for n in names:
            entry = doc[n]
            if not entry.get("found"):
                cells.append("not found" if key == "version" else "")
                continue
            value = entry.get(key, "")
            if key in ("changelog_url", "download_check_url") and value:
                value = f"[link]({value})"
            elif key in ("version", "ota_version", "md5") and value:
                value = f"`{value}`"
            elif key == "mode":
                value = f"{value}, hop {entry.get('hops')}"
            cells.append(md_cell(value))
        lines.append(f"| {title} | " + " | ".join(cells) + " |")
    if notes:
        lines.append("| Status | " + " | ".join(md_cell(notes.get(n, "")) for n in names) + " |")
    return "\n".join(lines)


def cmd_table(args):
    with open(args.json, encoding="utf-8") as fh:
        doc = json.load(fh)
    notes = {}
    for item in args.note or []:
        key, _, text = item.partition("=")
        notes[key] = text
    print(render_table(doc, notes))
    return 0


def cmd_selftest(_args):
    good = {
        "CPH2723_17.0.1.201(EX01)": "CPH2723_17.0.1.201",
        "PKX110_17.0.1.201(CN01)": "PKX110_17.0.1.201",
        "CPH2723_16.0.9.401": "CPH2723_16.0.9.401",
        "  PKX110_17.0.0.104 (CN01)  ": "PKX110_17.0.0.104",
        "\tCPH2723_17.0.1.201\n": "CPH2723_17.0.1.201",
    }
    bad = ["CPH2723_17.0.1(EX01)", "PKX_110_16.0.3.501", "CPH2723_17.0.1.201-r2",
           "CPH2723_17.0.1.201(EX01)x", "CPH2723_17.0 .1.201", "", None]
    failures = 0
    for raw, want in good.items():
        try:
            got = normalize_version(raw)
        except ValueError as exc:
            got = f"ValueError: {exc}"
        if got != want:
            failures += 1
            print(f"FAIL normalize({raw!r}) = {got!r}, want {want!r}")
    for raw in bad:
        try:
            got = normalize_version(raw)
            failures += 1
            print(f"FAIL normalize({raw!r}) = {got!r}, want ValueError")
        except ValueError:
            pass
    key, iv = os.urandom(16), os.urandom(16)
    if aes_ctr(aes_ctr(b"round trip", key, iv), key, iv) != b"round trip":
        failures += 1
        print("FAIL AES-CTR round trip")
    for url, ok in (("https://h.example/a.zip?x=1&Signature=a%2Fb", True),
                    ("https://h.example/a.zip?x=$(id)", False), ('https://h.example/"a', False)):
        if bool(SAFE_URL_RE.match(url)) != ok:
            failures += 1
            print(f"FAIL safe URL check for {url!r}")
    print("selftest: " + ("ok" if failures == 0 else f"{failures} failure(s)"))
    return 1 if failures else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("query", help="walk the OTA chain for both devices")
    q.add_argument("--oos-seed", help=f"seed otaVersion for OOS (env {DEVICES['oos']['seed_env']})")
    q.add_argument("--cos-seed", help=f"seed otaVersion for COS (env {DEVICES['cos']['seed_env']})")
    q.add_argument("--sleep", type=float, default=float(os.environ.get("OTA_QUERY_SLEEP") or 15),
                   help="seconds between queries to one host (env OTA_QUERY_SLEEP, default 15)")
    q.add_argument("--max-hops", type=int, default=8)
    q.add_argument("--out", help="also write the JSON document to this file")
    q.set_defaults(func=cmd_query)

    r = sub.add_parser("resolve", help="print the verified CDN URL for one device of a query result")
    r.add_argument("json", help="file written by query --out")
    r.add_argument("device", choices=sorted(DEVICES))
    r.set_defaults(func=cmd_resolve)

    t = sub.add_parser("table", help="render a query result as Markdown")
    t.add_argument("json")
    t.add_argument("--note", action="append", metavar="DEVICE=TEXT", help="add a Status row cell")
    t.set_defaults(func=cmd_table)

    s = sub.add_parser("selftest", help="offline checks")
    s.set_defaults(func=cmd_selftest)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OtaError, ValueError) as exc:
        log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
