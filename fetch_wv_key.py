import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

from pywidevine.pssh import PSSH

CH_JSON_URL = os.environ.get(
    "CH_JSON_URL", "https://iptvmax.site/Premium/jio/ch.json"
).strip()
HMAC_URL = os.environ.get(
    "HMAC_URL", "https://iptvmax.site/Premium/jio/hmac.php"
).strip()

UA_HEADERS = {
    "User-Agent": "plaYtv/7.1.3 (Linux;Android 14) ExoPlayerLib/2.11.7",
    "Accept": "*/*",
}

PRINT_LOCK = threading.Lock()
DATA_LOCK = threading.Lock()

WIDEVINE_SYSTEM_ID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"


def log(msg: str) -> None:
    with PRINT_LOCK:
        print(msg, flush=True)


def http_get_text(url: str, timeout: int = 15, retries: int = 2) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(f"GET failed ({url}): {last_err}")


def fetch_live_cookie_once(hmac_url: str, timeout: int = 15) -> str:
    raw = http_get_text(hmac_url, timeout=timeout, retries=3).strip()
    if not raw:
        raise RuntimeError("hmac.php कडून रिकामा रिस्पॉन्स आला.")

    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            cookies_obj = data.get("cookies")
            if isinstance(cookies_obj, dict) and cookies_obj.get("live"):
                return str(cookies_obj["live"]).strip()
            if data.get("live"):
                return str(data["live"]).strip()
    except Exception:
        pass

    match = re.search(r"__hdnea__=[^\s\"'&]+", raw)
    if match:
        return match.group(0).strip()

    raise RuntimeError("hmac.php रिस्पॉन्समध्ये 'live' cookie सापडली नाही.")


def append_cookie_to_url(channel_url: str, live_cookie: str) -> str:
    url = channel_url.strip()
    cookie = live_cookie.strip().lstrip("?&")
    if not url or not cookie:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{cookie}"


def extract_pssh_from_mpd(mpd_xml: str) -> str | None:
    # 1) pywidevine PSSH.from_mpd वापरून प्रयत्न
    try:
        pssh_obj = PSSH.from_mpd(mpd_xml)
        if pssh_obj:
            b64_val = str(pssh_obj).strip()
            if b64_val:
                return b64_val
    except Exception:
        pass

    # 2) XML fallback: Widevine ContentProtection मधील cenc:pssh काढणे
    try:
        root = ET.fromstring(mpd_xml)
        ns = {
            "mpd": "urn:mpeg:dash:schema:mpd:2011",
            "cenc": "urn:mpeg:cenc:2013",
        }
        for cp in root.findall(".//mpd:ContentProtection", ns):
            scheme_id = (cp.attrib.get("schemeIdUri") or "").lower()
            if WIDEVINE_SYSTEM_ID in scheme_id or not scheme_id:
                pssh_el = cp.find("cenc:pssh", ns)
                if pssh_el is not None and pssh_el.text and pssh_el.text.strip():
                    return pssh_el.text.strip()
    except Exception:
        pass

    # 3) Regex fallback
    m = re.search(r"<(?:[a-zA-Z0-9_]+:)?pssh[^>]*>([^<]+)</(?:[a-zA-Z0-9_]+:)?pssh>", mpd_xml)
    if m and m.group(1).strip():
        return m.group(1).strip()

    return None


def process_channel(
    idx: int,
    total: int,
    ch: dict,
    live_cookie: str,
    timeout: int,
    results: dict[str, str],
    missing: list[tuple[str, str, str]],
) -> None:
    cid = str(ch.get("channel_id") or "").strip()
    cname = str(ch.get("channel_name") or ch.get("name") or "Unknown").strip()
    curl = str(ch.get("channel_url") or "").strip()

    if not curl:
        with DATA_LOCK:
            missing.append((cid, cname, "channel_url नाही"))
        log(f"[{idx}/{total}] {cid} ({cname}) -> Missing: channel_url नाही")
        return

    final_url = append_cookie_to_url(curl, live_cookie)

    try:
        mpd_xml = http_get_text(final_url, timeout=timeout, retries=2)
        if not mpd_xml.strip() or "<MPD" not in mpd_xml and "<mpd" not in mpd_xml.lower():
            with DATA_LOCK:
                missing.append((cid, cname, "वैध MPD मिळाला नाही"))
            log(f"[{idx}/{total}] {cid} ({cname}) -> Missing: वैध MPD मिळाला नाही")
            return
    except Exception as e:
        with DATA_LOCK:
            missing.append((cid, cname, f"MPD fetch error: {e}"))
        log(f"[{idx}/{total}] {cid} ({cname}) -> Missing: MPD fetch error ({e})")
        return

    pssh_b64 = extract_pssh_from_mpd(mpd_xml)
    if not pssh_b64:
        with DATA_LOCK:
            missing.append((cid, cname, "PSSH सापडला नाही"))
        log(f"[{idx}/{total}] {cid} ({cname}) -> Missing: PSSH सापडला नाही")
        return

    with DATA_LOCK:
        results[cid] = pssh_b64
    log(f"[{idx}/{total}] {cid} ({cname}) -> PSSH OK: {pssh_b64[:36]}...")


def main() -> int:
    workers = max(1, int(os.environ.get("WORKERS", "12") or "12"))
    timeout = max(5, int(os.environ.get("HTTP_TIMEOUT", "15") or "15"))
    out_pssh_file = os.environ.get("OUT_PSSH_FILE", "pssh_list.json").strip()

    # 1) Live cookie फक्त एकदाच घेणे
    try:
        live_cookie = fetch_live_cookie_once(HMAC_URL, timeout=timeout)
        log(f"Live cookie मिळाली (एकदाच): {live_cookie[:45]}...")
    except Exception as e:
        log(f"Error: Live cookie घेता आली नाही -> {e}")
        return 1

    # 2) ch.json मधून चॅनेल्स वाचणे
    try:
        raw_ch = http_get_text(CH_JSON_URL, timeout=timeout, retries=3)
        channels = json.loads(raw_ch)
    except Exception as e:
        log(f"Error: ch.json वाचता आला नाही -> {e}")
        return 1

    if not isinstance(channels, list):
        log("Error: ch.json हा list स्वरूपात नाही.")
        return 1

    total = len(channels)
    log(f"एकूण चॅनेल्स: {total} | Workers: {workers}\n")

    results: dict[str, str] = {}
    missing: list[tuple[str, str, str]] = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                process_channel,
                idx,
                total,
                ch if isinstance(ch, dict) else {},
                live_cookie,
                timeout,
                results,
                missing,
            )
            for idx, ch in enumerate(channels, start=1)
        ]
        for fut in as_completed(futures):
            fut.result()

    if out_pssh_file:
        with open(out_pssh_file, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=4, ensure_ascii=False)

    print("\n" + "=" * 50)
    print(f"PSSH मिळालेले चॅनेल्स: {len(results)} / {total}")
    print(f"MPD किंवा PSSH न मिळालेले चॅनेल्स: {len(missing)}")
    print("=" * 50)

    if missing:
        for cid, cname, reason in missing:
            print(f"ID: {cid} | Name: {cname} | Reason: {reason}")
    else:
        print("सर्व चॅनेल्सचे MPD आणि PSSH मिळाले आहेत.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
    
