import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from pywidevine.cdm import Cdm
from pywidevine.device import Device
from pywidevine.pssh import PSSH

UA = {"User-Agent": "plaYtv/7.1.3 (Linux;Android 14) ExoPlayerLib/2.11.7"}
BROWSER_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
        "Chrome/130.0.0.0 Mobile Safari/537.36"
    )
}

CDM_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
PRINT_LOCK = threading.Lock()


def log(msg: str) -> None:
    with PRINT_LOCK:
        print(msg, flush=True)


def b64u_from_bytes(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def hex_to_b64u(hex_str: str) -> str:
    clean = hex_str.strip().replace("-", "")
    return b64u_from_bytes(bytes.fromhex(clean))


def should_retry_error(err: Exception) -> bool:
    if isinstance(err, urllib.error.HTTPError):
        return err.code in (403, 408, 429, 500, 502, 503, 504, 508)
    msg = str(err).lower()
    return any(
        tok in msg
        for tok in (
            "111",
            "connection refused",
            "508",
            "loop detected",
            "403",
            "timed out",
            "temporarily unavailable",
            "reset by peer",
        )
    )


def http_get_json(url: str, timeout: int = 15, headers: dict | None = None, retries: int = 3):
    hdrs = headers if headers is not None else UA
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="ignore").strip()
                if raw:
                    return json.loads(raw)
        except Exception as e:
            last_err = e
            if attempt < retries - 1 and should_retry_error(e):
                time.sleep(0.5 * (attempt + 1))
                continue
            break
    raise RuntimeError(f"JSON fetch failed for {url}: {last_err}")


def resolve_ch_file(wvd_path: str) -> str:
    explicit = os.environ.get("CH_FILE", "").strip()
    if explicit:
        return explicit
    wvd_dir = os.path.dirname(os.path.abspath(wvd_path))
    return os.path.join(wvd_dir, "ch.json")


def load_channels_from_file(ch_file: str) -> list[dict]:
    if not os.path.isfile(ch_file):
        raise FileNotFoundError(f"{ch_file} फाइल सापडली नाही.")
    with open(ch_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"{ch_file} JSON list स्वरूपात नाही.")
    return data


def post_wv_license(
    wv_url: str,
    challenge: bytes,
    timeout: int = 15,
    retries: int = 3,
) -> dict:
    last_err = None
    form_body = urllib.parse.urlencode(
        {"challenge_b64": b64u_from_bytes(challenge)}
    ).encode("utf-8")

    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                wv_url,
                data=form_body,
                headers={"Content-Type": "application/x-www-form-urlencoded", **UA},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.loads(r.read().decode("utf-8", errors="ignore"))
            http_code = int(res.get("http_code") or 0)
            if http_code in (403, 429, 500, 502, 503, 504, 508) and attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
                continue
            return res
        except Exception as e:
            last_err = e
            if attempt < retries - 1 and should_retry_error(e):
                time.sleep(0.5 * (attempt + 1))
                continue
            break
    raise RuntimeError(f"wv.php request failed: {last_err}")


def load_existing_coo(out_file: str) -> list[dict]:
    if not os.path.isfile(out_file):
        return []
    try:
        with open(out_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("keys"), list):
            return [item for item in data["keys"] if isinstance(item, dict)]
    except Exception:
        pass
    return []


def build_key_entry(
    cid: str,
    selected_pairs: list[tuple[str, str]],
    channel_name: str = "",
) -> dict:
    first_kid, first_k = selected_pairs[0]
    entry: dict = {
        "channel_id": str(cid),
    }
    if channel_name:
        entry["channel_name"] = channel_name

    entry.update(
        {
            "kty": "oct",
            "kid": hex_to_b64u(first_kid),
            "k": hex_to_b64u(first_k),
            "hex_kid": first_kid,
            "hex_k": first_k,
        }
    )

    for idx, (kid_h, k_h) in enumerate(selected_pairs[1:], start=2):
        k_field = "K2" if idx == 2 else f"k{idx}"
        entry[f"kid{idx}"] = hex_to_b64u(kid_h)
        entry[k_field] = hex_to_b64u(k_h)
        entry[f"hex_kid{idx}"] = kid_h
        entry[f"hex_k{idx}"] = k_h

    entry["hex_pair"] = ",".join(f"{kid_h}:{k_h}" for kid_h, k_h in selected_pairs)
    return entry


def fetch_channel_matched_pairs(
    cid: str,
    aa_base: str,
    wv_base: str,
    cdm: Cdm,
    timeout: int = 15,
) -> tuple[list[tuple[str, str]], str | None]:
    aa_url = f"{aa_base}?id={urllib.parse.quote(cid)}"
    aa_data = http_get_json(aa_url, timeout=timeout, headers=BROWSER_UA, retries=3)

    mpd = aa_data.get("mpd") or {}
    mpd_key_url = (mpd.get("key") or "").strip()
    wv_pssh_b64 = (aa_data.get("pssh_b64") or mpd.get("pssh_b64") or "").strip()

    mpd_kids: list[str] = []
    for mk in (aa_data.get("mpd_kids") or mpd.get("mpd_kids") or []):
        mkl = str(mk).replace("-", "").lower().strip()
        if mkl and mkl not in mpd_kids:
            mpd_kids.append(mkl)

    if not mpd_key_url or not wv_pssh_b64:
        return [], f"mpd.key किंवा pssh_b64 मिळाला नाही ({aa_data.get('pssh_error') or 'empty'})"

    with CDM_LOCK:
        session_id = cdm.open()
        challenge = cdm.get_license_challenge(session_id, PSSH(wv_pssh_b64))

    try:
        req_url = (
            f"{wv_base}?id={urllib.parse.quote(cid)}"
            f"&u={b64u_from_bytes(mpd_key_url.encode('utf-8'))}&keep_token=1"
        )
        res = post_wv_license(req_url, challenge, timeout=timeout, retries=3)

        http_code = int(res.get("http_code") or 0)
        resp_b64 = res.get("resp_b64") or ""
        if http_code != 200 or not resp_b64:
            snip = (res.get("resp_text_snip") or "").strip().replace("\n", " ")[:80]
            return [], f"wv.php http_code={http_code} {snip}".strip()

        key_map: dict[str, str] = {}
        ordered_kids: list[str] = []

        with CDM_LOCK:
            cdm.parse_license(session_id, base64.b64decode(resp_b64))
            for k in cdm.get_keys(session_id):
                if str(k.type) == "CONTENT":
                    kh = k.kid.hex.lower()
                    vh = k.key.hex().lower()
                    if kh not in key_map:
                        key_map[kh] = vh
                        ordered_kids.append(kh)
    finally:
        with CDM_LOCK:
            cdm.close(session_id)

    selected_kids = [k for k in mpd_kids if k in key_map] if mpd_kids else ordered_kids
    return [(k, key_map[k]) for k in selected_kids], None


def upsert_key_entry(keys_list: list[dict], new_entry: dict) -> None:
    target_cid = str(new_entry.get("channel_id") or "").strip()
    target_kid = new_entry.get("kid")
    target_hex_kid = new_entry.get("hex_kid")

    for i, existing in enumerate(keys_list):
        existing_cid = str(existing.get("channel_id") or "").strip()
        if target_cid and existing_cid == target_cid:
            keys_list[i] = new_entry
            return
        if (target_kid and existing.get("kid") == target_kid) or (
            target_hex_kid and existing.get("hex_kid") == target_hex_kid
        ):
            keys_list[i] = new_entry
            return

    keys_list.append(new_entry)


def process_one_channel(
    idx: int,
    total: int,
    cid: str,
    channel_name: str,
    aa_base: str,
    wv_base: str,
    cdm: Cdm,
    keys_list: list[dict],
    delay: float,
    timeout: int,
) -> None:
    try:
        selected, reason = fetch_channel_matched_pairs(
            cid, aa_base, wv_base, cdm, timeout=timeout
        )
        if not selected:
            msg = f"Skip ({reason})" if reason else "Skip (no matched CONTENT keys)"
            log(f"[{idx}/{total}] {cid} -> {msg}")
        else:
            entry_obj = build_key_entry(cid, selected, channel_name=channel_name)
            with STATE_LOCK:
                upsert_key_entry(keys_list, entry_obj)
            log(
                f"[{idx}/{total}] {cid} -> {len(selected)} KIDs saved -> "
                f"Coo.json updated ({entry_obj['hex_pair']})"
            )
    except Exception as e:
        log(f"[{idx}/{total}] {cid} -> Error: {e}")

    if delay > 0:
        time.sleep(delay)


def main() -> int:
    start_ts = time.time()
    aa_base = os.environ.get("AA_BASE", "https://iptvmax.site/Premium/jio/aa.php").strip()
    wv_base = os.environ.get("WV_BASE", "https://iptvmax.site/Premium/jio/wv.php").strip()
    wvd_path = os.environ.get("WVD_PATH", "device.wvd").strip()
    out_file = os.environ.get("OUT_FILE", "Coo.json").strip()
    channel_ids_raw = os.environ.get("CHANNEL_IDS", "").strip()
    limit = int(os.environ.get("CHANNEL_LIMIT", "0") or "0")
    delay = float(os.environ.get("REQUEST_DELAY", "0.15") or "0.15")
    workers = max(1, int(os.environ.get("WORKERS", "6") or "6"))
    timeout = max(5, int(os.environ.get("HTTP_TIMEOUT", "15") or "15"))

    if not os.path.isfile(wvd_path):
        log(f"Error: {wvd_path} फाइल सापडली नाही.")
        return 1

    ch_file = resolve_ch_file(wvd_path)

    try:
        channels_data = load_channels_from_file(ch_file)
    except Exception as e:
        log(f"Error: {e}")
        return 1

    allowed_ids = {
        x.strip() for x in channel_ids_raw.split(",") if x.strip()
    }

    seen_ids: set[str] = set()
    channels_to_run: list[tuple[str, str]] = []
    for entry in channels_data:
        if isinstance(entry, dict) and entry.get("channel_id") is not None:
            cid = str(entry["channel_id"]).strip()
            if not cid or cid in seen_ids:
                continue
            if allowed_ids and cid not in allowed_ids:
                continue
            seen_ids.add(cid)
            cname = str(
                entry.get("channel_name")
                or entry.get("name")
                or entry.get("title")
                or ""
            ).strip()
            channels_to_run.append((cid, cname))

    if limit > 0:
        channels_to_run = channels_to_run[:limit]

    total = len(channels_to_run)
    log(f"ch.json पाथ: {ch_file} | एकूण चॅनेल्स: {total} | Workers: {workers} | Delay: {delay}s")

    existing_keys = load_existing_coo(out_file)
    keys_list: list[dict] = list(existing_keys)

    device = Device.load(wvd_path)
    cdm = Cdm.from_device(device)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                process_one_channel,
                idx,
                total,
                cid,
                cname,
                aa_base,
                wv_base,
                cdm,
                keys_list,
                delay,
                timeout,
            )
            for idx, (cid, cname) in enumerate(channels_to_run, start=1)
        ]
        for fut in as_completed(futures):
            fut.result()

    with open(out_file, "w", encoding="utf-8") as f:
        json.dump({"keys": keys_list}, f, indent=4, ensure_ascii=False)

    elapsed = time.time() - start_ts
    log(f"\nपूर्ण झाले! ({elapsed:.1f}s) {out_file} मध्ये एकूण {len(keys_list)} entries सेव्ह केल्या आहेत.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
