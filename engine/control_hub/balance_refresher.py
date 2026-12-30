"""Native pure-Python Aliyun Bailian Coupon & DeepSeek Balance auto-refresher (zero LLM tokens)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .ssot.paths import BoxPaths
from .ssot.secrets_store import SecretsStore


ALIYUN_ENDPOINT = "https://business.aliyuncs.com/"
ALIYUN_HOST = "business.aliyuncs.com"
ALIYUN_VERSION = "2023-09-30"
ALIYUN_ACTION = "DescribeCoupon"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _rfc3986(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="-_.~")


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sign_aliyun_acs3(ak_id: str, ak_secret: str, params: dict[str, Any]) -> tuple[str, dict[str, str]]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nonce = str(uuid.uuid4())
    query = "&".join(f"{_rfc3986(k)}={_rfc3986(params[k])}" for k in sorted(params.keys()))
    empty_hash = _sha256_hex("")
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "host": ALIYUN_HOST,
        "x-acs-action": ALIYUN_ACTION,
        "x-acs-content-sha256": empty_hash,
        "x-acs-date": now_iso,
        "x-acs-signature-nonce": nonce,
        "x-acs-version": ALIYUN_VERSION,
    }
    sorted_keys = sorted(headers.keys())
    signed_headers = ";".join(sorted_keys)
    canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted_keys)
    canonical_req = "\n".join(["POST", "/", query, canonical_headers, signed_headers, empty_hash])
    string_to_sign = f"ACS3-HMAC-SHA256\n{_sha256_hex(canonical_req)}"
    signature = hmac.new(ak_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = f"ACS3-HMAC-SHA256 Credential={ak_id},SignedHeaders={signed_headers},Signature={signature}"
    headers["Accept"] = "application/json"
    return f"{ALIYUN_ENDPOINT}?{query}", headers


def _to_float(val: Any) -> float:
    try:
        return float(str(val).replace(",", "").strip())
    except Exception:
        return 0.0


def _resolve_aliyun_creds(secrets: SecretsStore) -> tuple[str, str]:
    ak_id = secrets.get_secret("DFY_ALIYUN_AK_ID")
    ak_secret = secrets.get_secret("DFY_ALIYUN_AK_SECRET")
    if ak_id and ak_secret:
        return ak_id, ak_secret
    # Fallback to user-level ~/.dsh/aliyun-coupon.json if present
    cred_p = Path(os.environ.get("ALIYUN_COUPON_CREDENTIAL") or (Path.home() / ".dsh" / "aliyun-coupon.json"))
    if cred_p.is_file():
        try:
            raw = json.loads(cred_p.read_text(encoding="utf-8-sig"))
            ak_id = str(raw.get("akId") or raw.get("aliyunAkId") or raw.get("AccessKeyId") or "").strip()
            ak_secret = str(raw.get("akSecret") or raw.get("aliyunAkSecret") or raw.get("AccessKeySecret") or "").strip()
            if ak_id and ak_secret:
                return ak_id, ak_secret
        except Exception:
            pass
    return "", ""


def fetch_aliyun_coupons(secrets: SecretsStore, timeout: float = 12.0) -> dict[str, Any]:
    ak_id, ak_secret = _resolve_aliyun_creds(secrets)
    if not ak_id or not ak_secret:
        return {"ok": False, "error": "未配置阿里云 AK/SK (DFY_ALIYUN_AK_ID / DFY_ALIYUN_AK_SECRET)"}
    all_rows: list[dict[str, Any]] = []
    total_count = 0
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        for page in range(1, 11):
            url, headers = _sign_aliyun_acs3(ak_id, ak_secret, {"CurrentPage": page, "PageSize": 50})
            resp = client.post(url, headers=headers, content=b"")
            if resp.status_code >= 400:
                return {"ok": False, "error": f"Aliyun HTTP {resp.status_code}: {resp.text[:160]}"}
            data = resp.json()
            rows = data.get("Data") if isinstance(data.get("Data"), list) else []
            all_rows.extend(r for r in rows if isinstance(r, dict))
            total_count = int(data.get("TotalCount") or total_count or len(all_rows))
            if not rows or len(all_rows) >= total_count:
                break
    available = [r for r in all_rows if str(r.get("Status") or "").lower() == "available"]
    usable = available or all_rows
    total_remain = sum(_to_float(r.get("RemainAmount")) for r in usable)
    total_face = sum(_to_float(r.get("Amount")) for r in usable)
    expiries = sorted(str(r.get("EndTime")) for r in usable if r.get("EndTime"))
    return {
        "ok": True,
        "face": round(total_face, 4),
        "balance": round(total_remain, 10),
        "decrease": round(max(0.0, total_face - total_remain), 10),
        "count": len(usable),
        "nearestExpiry": expiries[0] if expiries else None,
    }


def fetch_deepseek_balance(secrets: SecretsStore, timeout: float = 12.0) -> dict[str, Any]:
    api_key = secrets.get_secret("DFY_DEEPSEEK_API_KEY")
    if not api_key:
        return {"ok": False, "error": "未配置 DeepSeek API Key (DFY_DEEPSEEK_API_KEY)"}
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        resp = client.get(DEEPSEEK_BALANCE_URL, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        if resp.status_code >= 400:
            return {"ok": False, "error": f"DeepSeek HTTP {resp.status_code}: {resp.text[:160]}"}
        data = resp.json()
    infos = data.get("balance_infos") if isinstance(data.get("balance_infos"), list) else []
    cny = next((x for x in infos if str(x.get("currency") or "").upper() == "CNY"), infos[0] if infos else None)
    if not isinstance(cny, dict):
        return {"ok": False, "error": "DeepSeek 返回缺少 balance_infos"}
    return {
        "ok": True,
        "currency": str(cny.get("currency") or "CNY"),
        "total": str(cny.get("total_balance") or "0.00"),
        "granted": str(cny.get("granted_balance") or "0.00"),
        "toppedUp": str(cny.get("topped_up_balance") or "0.00"),
        "is_available": bool(data.get("is_available", True)),
    }


def refresh_balances_now(paths: BoxPaths, secrets: SecretsStore) -> dict[str, Any]:
    """Fetch fresh Aliyun Bailian & DeepSeek balances and persist compatible snapshots."""
    now_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    existing: dict[str, Any] = {}
    if paths.balance_snapshot_file.is_file():
        try:
            loaded = json.loads(paths.balance_snapshot_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            pass

    ali_res = fetch_aliyun_coupons(secrets)
    ds_res = fetch_deepseek_balance(secrets)

    ali_obj = (
        {
            "face": ali_res["face"],
            "balance": ali_res["balance"],
            "decrease": ali_res["decrease"],
            "count": ali_res["count"],
            "nearestExpiry": ali_res["nearestExpiry"],
        }
        if ali_res.get("ok")
        else existing.get("aliyun")
    )
    ds_obj = (
        {"currency": ds_res["currency"], "total": ds_res["total"]}
        if ds_res.get("ok")
        else existing.get("ds")
    )

    payload = {"at": now_iso, "aliyun": ali_obj, "ds": ds_obj}
    if ali_obj is not None or ds_obj is not None:
        _atomic_write_json(paths.balance_snapshot_file, payload)
        # Mirror into pet-data so desktop pet balance animations stay synced
        pet_snap = paths.pet_data_dir / "dsh-pet" / "aliyun-coupon.json"
        if pet_snap.parent.is_dir():
            _atomic_write_json(pet_snap, payload)

    if ds_res.get("ok"):
        rec = {
            "at": now_iso,
            "currency": ds_res["currency"],
            "total": ds_res["total"],
            "granted": ds_res["granted"],
            "toppedUp": ds_res["toppedUp"],
        }
        _append_jsonl(paths.official_balance_jsonl, rec)
        pet_log = paths.pet_data_dir / "dsh-pet" / "official-balance.jsonl"
        if pet_log.parent.is_dir():
            _append_jsonl(pet_log, rec)

    return {
        "ok": bool(ali_res.get("ok") or ds_res.get("ok")),
        "at": now_iso,
        "snapshot": payload,
        "aliyun_status": {"ok": bool(ali_res.get("ok")), "error": ali_res.get("error", "")},
        "deepseek_status": {"ok": bool(ds_res.get("ok")), "error": ds_res.get("error", "")},
    }


def start_balance_auto_refresher(paths: BoxPaths, secrets: SecretsStore, interval_sec: float = 300.0) -> threading.Event:
    """Start a lightweight background thread refreshing balances every 5 minutes (0 LLM tokens)."""
    stop_evt = threading.Event()

    def _loop() -> None:
        # Initial slight delay so startup stays instant
        if stop_evt.wait(4.0):
            return
        while not stop_evt.is_set():
            try:
                refresh_balances_now(paths, secrets)
            except Exception:
                pass
            if stop_evt.wait(max(60.0, float(interval_sec))):
                break

    t = threading.Thread(target=_loop, name="dfy-balance-refresher", daemon=True)
    t.start()
    return stop_evt
