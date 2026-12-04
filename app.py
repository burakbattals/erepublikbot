import time
import threading
import requests
import os
import re
import json
import shlex
from flask import Flask, jsonify, request
from bs4 import BeautifulSoup

app = Flask(__name__)

# --- ROUND KİLİDİ ÖNBELLEĞİ (Render, 3 saat, kullanıcı bazlı) ---
# Aynı backend'i birden fazla oyuncu kullanabilir. Bu nedenle round kilidi
# artık citizen ID ile ayrılır; bir oyuncunun kilidi diğer oyuncunun aramasını
# veya deploy akışını durduramaz.
API_SECRET = os.environ.get("API_SECRET", "")
ROUND_LOCK_TTL_SECONDS = 3 * 3600
_round_locks = {}
_round_lock_lock = threading.Lock()
_empty_front_locks = {}
_empty_front_lock = threading.Lock()


def _check_api_secret():
    if not API_SECRET:
        return False
    key = request.headers.get("X-Api-Key") or request.args.get("key")
    return key == API_SECRET


@app.route('/round-lock', methods=['GET'])
def round_lock_get():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    citizen_id = _license_citizen_id(request.args.get("citizenId"))
    if not citizen_id:
        return jsonify({"error": "citizenId gerekli"}), 400
    with _round_lock_lock:
        lock = dict(_round_locks.get(citizen_id) or {})
        age = time.time() - float(lock.get("updatedAt", 0) or 0)
        if lock.get("battleId") and age <= ROUND_LOCK_TTL_SECONDS:
            return jsonify({
                "battleId": lock["battleId"],
                "battleZoneId": lock["battleZoneId"],
                "spent": lock.get("spent"),
                "ageSeconds": int(age),
            })
        return jsonify({"battleId": None, "battleZoneId": None, "spent": None})


@app.route('/round-lock', methods=['POST'])
def round_lock_set():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    citizen_id = _license_citizen_id(body.get("citizenId"))
    if not citizen_id:
        return jsonify({"error": "citizenId gerekli"}), 400
    battle_id = body.get("battleId") or None
    battle_zone_id = body.get("battleZoneId") or None
    spent = body.get("spent")
    with _round_lock_lock:
        if battle_id and battle_zone_id:
            lock = _round_locks.setdefault(citizen_id, {})
            lock["battleId"] = str(battle_id)
            lock["battleZoneId"] = str(battle_zone_id)
            if isinstance(spent, (int, float)):
                lock["spent"] = spent
            lock["updatedAt"] = time.time()
        else:
            # boş gönderilirse kilidi temizle (round bitti/tamamlandı)
            _round_locks.pop(citizen_id, None)
    return jsonify({"ok": True})


@app.route('/empty-front-lock', methods=['POST'])
def empty_front_lock_claim():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    battle_id = str(body.get("battleId") or "")
    zone_id = str(body.get("battleZoneId") or "")
    division = str(body.get("division") or "")
    citizen_id = _license_citizen_id(body.get("citizenId"))
    if not battle_id or not zone_id or not division or not citizen_id:
        return jsonify({"error": "battleId, battleZoneId, division ve citizenId gerekli"}), 400
    key = f"{battle_id}:{zone_id}:{division}"
    now = time.time()
    ttl = max(60, min(1800, int(body.get("ttlSeconds") or 900)))
    with _empty_front_lock:
        old = _empty_front_locks.get(key)
        if old and now - old["updatedAt"] <= old["ttl"] and old["citizenId"] != citizen_id:
            return jsonify({"claimed": False, "ownerCitizenId": old["citizenId"]})
        _empty_front_locks[key] = {"citizenId": citizen_id, "updatedAt": now, "ttl": ttl}
        for stale_key, item in list(_empty_front_locks.items()):
            if now - item["updatedAt"] > item["ttl"]:
                _empty_front_locks.pop(stale_key, None)
    return jsonify({"claimed": True, "key": key, "ttlSeconds": ttl})


# --- TELEGRAM (modul seviyesinde - hem bot_loop hem Flask route'lari kullanabilsin) ---
TG_TOKEN = os.environ.get("TG_TOKEN", "BURAYA_TOKEN_KOYUN")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "BURAYA_CHAT_ID_KOYUN")
TG_URL = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"

# --- ULTIMATE ASİSTAN LİSANS / ONAY SİSTEMİ ---
# OWNER_CITIZEN_ID Render Environment'ta tanımlanmalıdır. Bu hesap her zaman
# sınırsızdır; Telegram komutlarıyla süresi kısaltılamaz veya iptal edilemez.
LICENSE_OWNER_CITIZEN_ID = re.sub(r"\D", "", os.environ.get("OWNER_CITIZEN_ID", "").strip())
LICENSE_ADMIN_CHAT_ID = str(os.environ.get("LICENSE_ADMIN_CHAT_ID", TG_CHAT_ID)).strip()
LICENSE_FILE = os.environ.get("LICENSE_FILE", "/tmp/ultimate_licenses.json")
LICENSE_REQUEST_COOLDOWN = max(300, int(os.environ.get("LICENSE_REQUEST_COOLDOWN_SEC", "3600")))
_license_state = {"users": {}, "requests": {}}
_license_lock = threading.Lock()
_telegram_update_offset = 0



# Tampermonkey scripti (tarayici tarafi) bu listeyi periyodik cekip kendi
# panelinde gosterebilsin diye son bildirimleri hafizada tutuyoruz. Thread-safe
# olmasi icin basit bir kilit kullaniyoruz.
_recent_alerts = []
_recent_alerts_lock = threading.Lock()
MAX_RECENT_ALERTS = 30


def _record_alert(text):
    with _recent_alerts_lock:
        _recent_alerts.insert(0, {"time": time.time(), "text": text})
        del _recent_alerts[MAX_RECENT_ALERTS:]


def _send_tg_chat(chat_id, text, record=True):
    """Belirli bir Telegram sohbetine mesaj gönderir."""
    if record:
        _record_alert(text)
    try:
        resp = requests.post(
            TG_URL,
            json={"chat_id": str(chat_id), "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
        if resp.status_code != 200:
            print(f"Telegram gonderim hatasi: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        print(f"Telegram gonderim istisnasi: {e}")


def send_tg(text):
    """Owner/admin Telegram sohbetine genel bildirim gönderir."""
    _send_tg_chat(TG_CHAT_ID, text, record=True)


def _license_citizen_id(value):
    value = str(value or "").strip()
    return value if value.isdigit() else ""


def _license_is_owner(citizen_id):
    return bool(LICENSE_OWNER_CITIZEN_ID and str(citizen_id) == LICENSE_OWNER_CITIZEN_ID)


def _license_load():
    try:
        if not os.path.exists(LICENSE_FILE):
            return
        with open(LICENSE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            with _license_lock:
                _license_state["users"] = data.get("users") if isinstance(data.get("users"), dict) else {}
                _license_state["requests"] = data.get("requests") if isinstance(data.get("requests"), dict) else {}
    except Exception as exc:
        print(f"[LISANS] durum yüklenemedi: {exc}")


def _license_save():
    try:
        with _license_lock:
            data = json.dumps(_license_state, ensure_ascii=False)
        tmp = LICENSE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, LICENSE_FILE)
        backup = globals().get("_cloud_backup_async")
        if backup:
            backup(force=True)
    except Exception as exc:
        print(f"[LISANS] durum kaydedilemedi: {exc}")


def _license_status(citizen_id):
    citizen_id = _license_citizen_id(citizen_id)
    if not citizen_id:
        return {"authorized": False, "status": "invalid", "unlimited": False, "expiresAt": None}
    if _license_is_owner(citizen_id):
        return {"authorized": True, "status": "owner", "unlimited": True, "expiresAt": None}
    now = time.time()
    with _license_lock:
        record = dict(_license_state["users"].get(citizen_id) or {})
        req = dict(_license_state["requests"].get(citizen_id) or {})
    expires_at = record.get("expiresAt")
    unlimited = bool(record.get("unlimited"))
    valid_expiry = expires_at is not None and float(expires_at) > now
    if unlimited or valid_expiry:
        return {"authorized": True, "status": "active", "unlimited": unlimited,
                "expiresAt": None if unlimited else float(expires_at)}
    return {"authorized": False, "status": "pending" if req else "not_requested",
            "unlimited": False, "expiresAt": expires_at}


def _license_bind_telegram(citizen_id, chat_id):
    """Lisanslı kullanıcının kendi Telegram sohbetini kullanıcı kaydına bağlar."""
    citizen_id = _license_citizen_id(citizen_id)
    chat_id = str(chat_id or "").strip()
    if not citizen_id or not chat_id:
        return False, "Citizen ID ve Telegram sohbeti gerekli."
    if _license_is_owner(citizen_id):
        return False, "Owner hesabı ana Telegram sohbetini kullanır."
    status = _license_status(citizen_id)
    if not status.get("authorized"):
        return False, "Önce lisans onayı gerekir."
    with _license_lock:
        record = _license_state["users"].setdefault(citizen_id, {})
        record["telegramChatId"] = chat_id
        record["telegramBoundAt"] = time.time()
    _license_save()
    return True, "Telegram bildirimleri bu sohbete bağlandı."


def _license_unbind_telegram(citizen_id, chat_id):
    citizen_id = _license_citizen_id(citizen_id)
    chat_id = str(chat_id or "").strip()
    with _license_lock:
        record = _license_state["users"].get(citizen_id) or {}
        if str(record.get("telegramChatId") or "") != chat_id:
            return False
        record.pop("telegramChatId", None)
        record.pop("telegramBoundAt", None)
    _license_save()
    return True


def _license_request(citizen_id, script_version=""):
    citizen_id = _license_citizen_id(citizen_id)
    if not citizen_id:
        return {"ok": False, "error": "geçerli citizenId gerekli"}
    if _license_is_owner(citizen_id):
        return {"ok": True, **_license_status(citizen_id)}
    now = time.time()
    with _license_lock:
        previous = dict(_license_state["requests"].get(citizen_id) or {})
        notify = now - float(previous.get("requestedAt", 0) or 0) >= LICENSE_REQUEST_COOLDOWN
        _license_state["requests"][citizen_id] = {
            "requestedAt": now,
            "scriptVersion": str(script_version or "")[:40],
            "lastNotifiedAt": now if notify else previous.get("lastNotifiedAt", 0),
        }
    _license_save()
    if notify:
        send_tg(
            "ULTIMATE ASİSTAN LİSANS İSTEĞİ\n"
            f"Citizen ID: {citizen_id}\n"
            f"Sürüm: {str(script_version or '?')[:40]}\n\n"
            f"Onay: /onay {citizen_id} 30d\n"
            f"Sınırsız: /sinirsiz {citizen_id}\n"
            f"İptal: /iptal {citizen_id}"
        )
    return {"ok": True, "status": "pending", "authorized": False, "unlimited": False}


def _parse_license_duration(value):
    raw = str(value or "").strip().lower()
    if raw in {"sinirsiz", "sınırsız", "unlimited", "forever"}:
        return None, True
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            import datetime
            dt = datetime.datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp(), False
        except ValueError:
            return None, False
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(m|h|d|w|mo)", raw)
    if not match:
        return None, False
    amount = float(match.group(1))
    multiplier = {"m": 60, "h": 3600, "d": 86400, "w": 604800, "mo": 2592000}[match.group(2)]
    return time.time() + amount * multiplier, False


@app.route('/license/request', methods=['POST'])
def license_request_route():
    if not _check_api_secret():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    return jsonify(_license_request(body.get("citizenId"), body.get("scriptVersion")))


@app.route('/license/check', methods=['POST'])
def license_check_route():
    if not _check_api_secret():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    citizen_id = _license_citizen_id(body.get("citizenId"))
    if not citizen_id:
        return jsonify({"ok": False, "error": "geçerli citizenId gerekli"}), 400
    status = _license_status(citizen_id)
    if not status["authorized"] and status["status"] == "not_requested":
        status = {**status, **_license_request(citizen_id, body.get("scriptVersion"))}
    return jsonify({"ok": True, **status})


def _license_grant(citizen_id, duration):
    citizen_id = _license_citizen_id(citizen_id)
    if not citizen_id or _license_is_owner(citizen_id):
        return False, "Sahip hesabı değiştirilemez; zaten sınırsızdır."
    expires_at, unlimited = _parse_license_duration(duration)
    if not unlimited and (expires_at is None or expires_at <= time.time()):
        return False, "Süre biçimi geçersiz. Örnek: 30d, 12h, 2w veya 2027-01-31"
    with _license_lock:
        _license_state["users"][citizen_id] = {
            "unlimited": unlimited,
            "expiresAt": None if unlimited else expires_at,
            "grantedAt": time.time(),
            "grantedBy": LICENSE_ADMIN_CHAT_ID,
        }
    _license_save()
    return True, "Sınırsız" if unlimited else f"{duration}"


def _license_revoke(citizen_id):
    citizen_id = _license_citizen_id(citizen_id)
    if not citizen_id or _license_is_owner(citizen_id):
        return False
    with _license_lock:
        _license_state["users"].pop(citizen_id, None)
    _license_save()
    return True


def _handle_license_command(text, chat_id):
    try:
        parts = shlex.split(str(text or ""))
    except ValueError:
        return
    if not parts:
        return
    command = parts[0].lstrip("/").lower().split("@")[0]

    # Her kullanıcı kendi Telegram sohbetinden bağlama yapabilir. Bu komut
    # admin komutlarından bağımsızdır; lisanslı olmayan hesap bağlanamaz.
    if command in {"bagla", "bağla", "telegram", "bildirim"}:
        if len(parts) < 2:
            _send_tg_chat(chat_id, "Kullanım: /bagla CITIZEN_ID", record=False)
            return
        ok, detail = _license_bind_telegram(parts[1], chat_id)
        _send_tg_chat(
            chat_id,
            ("Telegram eşleştirme başarılı" if ok else "Telegram eşleştirme başarısız")
            + f": {detail}",
            record=False,
        )
        return

    if command in {"ayir", "ayır", "unlink"}:
        if len(parts) < 2:
            _send_tg_chat(chat_id, "Kullanım: /ayir CITIZEN_ID", record=False)
            return
        ok = _license_unbind_telegram(parts[1], chat_id)
        _send_tg_chat(
            chat_id,
            "Telegram eşleştirmesi kaldırıldı." if ok else "Bu sohbet bu Citizen ID ile eşleşmiyor.",
            record=False,
        )
        return

    # Lisans verme/iptal etme gibi yönetici komutları yalnızca owner/admin
    # sohbetinden çalışır.
    if str(chat_id) != LICENSE_ADMIN_CHAT_ID:
        return
    if command in {"onay", "approve"} and len(parts) >= 3:
        ok, detail = _license_grant(parts[1], parts[2])
        send_tg(("Lisans verildi" if ok else "Lisans verilemedi") + f": {parts[1]} ({detail})")
    elif command in {"sinirsiz", "unlimited"} and len(parts) >= 2:
        ok, detail = _license_grant(parts[1], "sinirsiz")
        send_tg(("Sınırsız lisans verildi" if ok else "Sınırsız lisans verilemedi") + f": {parts[1]} ({detail})")
    elif command in {"iptal", "revoke", "reddet"} and len(parts) >= 2:
        ok = _license_revoke(parts[1])
        send_tg(f"Lisans {'iptal edildi' if ok else 'iptal edilemedi/sahip hesabı korunuyor'}: {parts[1]}")
    elif command in {"lisanslar", "licenses"}:
        now = time.time()
        with _license_lock:
            rows = []
            for cid, record in _license_state["users"].items():
                if record.get("unlimited"):
                    rows.append(f"{cid}: sınırsız")
                elif float(record.get("expiresAt", 0) or 0) > now:
                    rows.append(f"{cid}: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(record['expiresAt']))}")
        send_tg("Aktif lisanslar:\n" + ("\n".join(rows) if rows else "(yok)"))


def _telegram_license_loop():
    global _telegram_update_offset
    if not TG_TOKEN or TG_TOKEN.startswith("BURAYA_"):
        return
    while True:
        try:
            response = requests.get(
                f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                params={"timeout": 20, "offset": _telegram_update_offset}, timeout=30)
            data = response.json() if response.ok else {}
            for update in data.get("result", []):
                _telegram_update_offset = max(_telegram_update_offset, int(update.get("update_id", 0)) + 1)
                message = update.get("message") or update.get("edited_message") or {}
                chat = message.get("chat") or {}
                _handle_license_command(message.get("text", ""), chat.get("id"))
        except Exception as exc:
            print(f"[LISANS] Telegram komut döngüsü hatası: {exc}")
            time.sleep(10)


# ============ RW PAYLASILAN DURUM (cihaz/tarayici bagimsiz) ============
# RW takibi (gecmis, bildirilenler, ilk kurulum bayragi) artik burada - Render
# sunucusunda - tutuluyor, tarayicinin kendi hafizasinda degil. Boylece PC'den
# de telefondan da acilsa, hangi cihaz olursa olsun AYNI veriyi okur/yazar.
# Kilit de burada, gercek bir threading.Lock ile ATOMIK - tarayici tarafinda
# yasadigimiz "iki taraf da ayni anda kilidi aldi" yarisi burada olusmaz.
_rw_state = {"alerted": {}, "history": {}, "cycles": {}, "occ": {}, "dbg": {}, "bootstrapped": False}
_rw_state_lock = threading.Lock()
_rw_scan_lock = {"owner": None, "ts": 0}
_rw_scan_lock_guard = threading.Lock()
RW_LOCK_STALE_SECONDS = 90


@app.route('/rw-state', methods=['GET'])
def get_rw_state():
    with _rw_state_lock:
        return jsonify(_rw_state)


@app.route('/rw-state', methods=['POST'])
def set_rw_state():
    body = request.get_json(force=True, silent=True) or {}
    with _rw_state_lock:
        if "alerted" in body:
            _rw_state["alerted"] = body["alerted"]
        if "history" in body:
            _rw_state["history"] = body["history"]
        if "cycles" in body:
            _rw_state["cycles"] = body["cycles"]
        if "occ" in body:
            _rw_state["occ"] = body["occ"]
        if "dbg" in body:
            _rw_state["dbg"] = body["dbg"]
        if "bootstrapped" in body:
            _rw_state["bootstrapped"] = body["bootstrapped"]
    _rw_persist()   # kilit DISINDA: icinde kendi kilidini aliyor
    return jsonify({"ok": True})


@app.route('/rw-restore', methods=['GET'])
def rw_restore_page():
    # Yedek JSON'u (eski /rw-state ciktisi) yapistirip sunucuya geri yuklemek icin basit sayfa.
    from flask import Response
    html = ("<meta charset='utf-8'><title>RW geri yukle</title>"
            "<body style='font-family:sans-serif;max-width:700px;margin:20px auto'>"
            "<h3>RW durumunu geri yukle</h3>"
            "<p>Eski /rw-state ciktisini asagiya yapistir.</p>"
            "<textarea id='t' style='width:100%;height:300px'></textarea><br>"
            "<button onclick=\"fetch('/rw-state',{method:'POST',headers:{'Content-Type':'application/json'},body:document.getElementById('t').value})"
            ".then(r=>r.json()).then(j=>document.getElementById('o').textContent=JSON.stringify(j)).catch(e=>document.getElementById('o').textContent='Hata: '+e)\">Geri yukle</button>"
            " <span id='o'></span></body>")
    return Response(html, mimetype='text/html')


@app.route('/rw-lock/acquire', methods=['POST'])
def acquire_rw_lock():
    body = request.get_json(force=True, silent=True) or {}
    owner = body.get("owner")
    if not owner:
        return jsonify({"acquired": False, "error": "owner gerekli"}), 400

    now = time.time()
    with _rw_scan_lock_guard:
        free = (_rw_scan_lock["owner"] is None) or (now - _rw_scan_lock["ts"] > RW_LOCK_STALE_SECONDS)
        if free:
            _rw_scan_lock["owner"] = owner
            _rw_scan_lock["ts"] = now
            return jsonify({"acquired": True})
        return jsonify({"acquired": False})


@app.route('/rw-lock/refresh', methods=['POST'])
def refresh_rw_lock():
    body = request.get_json(force=True, silent=True) or {}
    owner = body.get("owner")
    with _rw_scan_lock_guard:
        if _rw_scan_lock["owner"] == owner:
            _rw_scan_lock["ts"] = time.time()
            return jsonify({"ok": True})
        return jsonify({"ok": False})


@app.route('/rw-lock/release', methods=['POST'])
def release_rw_lock():
    body = request.get_json(force=True, silent=True) or {}
    owner = body.get("owner")
    with _rw_scan_lock_guard:
        if _rw_scan_lock["owner"] == owner:
            _rw_scan_lock["owner"] = None
    return jsonify({"ok": True})


@app.route('/')
def home():
    return "erepublik.tools Market Watcher Bot Aktif!"


@app.route('/recent-alerts')
def recent_alerts():
    with _recent_alerts_lock:
        return jsonify(list(_recent_alerts))


@app.route('/user-alert', methods=['POST'])
def user_alert():
    """Ultimate Asistan gibi yetkili istemcilerden gelen Telegram alarmı."""
    if not _check_api_secret():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    sender_citizen_id = _license_citizen_id(body.get("citizenId"))
    if not sender_citizen_id:
        return jsonify({"ok": True, "suppressed": True})
    status = _license_status(sender_citizen_id)
    if not status.get("authorized"):
        return jsonify({"ok": True, "suppressed": True})
    text = str(body.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "text gerekli"}), 400
    if len(text) > 4096:
        text = text[:4090] + "..."

    # Owner mevcut ortak TG_CHAT_ID'yi kullanır. Diğer kullanıcılar için
    # /bagla CITIZEN_ID ile kaydedilmiş chat ID kullanılır; bağlanmamışsa
    # bildirim bastırılır ve owner'a kesinlikle gönderilmez.
    target_chat_id = TG_CHAT_ID if _license_is_owner(sender_citizen_id) else None
    if target_chat_id is None:
        with _license_lock:
            record = dict(_license_state["users"].get(sender_citizen_id) or {})
        target_chat_id = str(record.get("telegramChatId") or "").strip() or None
    if not target_chat_id:
        return jsonify({"ok": True, "suppressed": True, "reason": "telegram_not_bound"})

    _send_tg_chat(target_chat_id, text, record=True)
    return jsonify({"ok": True, "chatIdBound": True})


# ============ ENERJI TAHMINI (cihaz/tarayici bagimsiz) ============
# Tarayici (Tampermonkey) her enerji okumasini buraya bildirir. Buradan
# dolum hizi (rate) hesaplanip "tahmini dolma zamani" saklaniyor. Ayrica
# bot_loop'un kendi dongusu bu zamani surekli kontrol ediyor - boylece
# TARAYICI KAPALI OLSA BILE, tahmin edilen an gelince Telegram'a mesaj gider.
_energy_state = {
    "current": None, "limit": None, "rate_per_min": None,
    "projected_full_at": None, "notified": True, "last_update": 0,
}
_energy_lock = threading.Lock()


@app.route('/energy-report', methods=['POST'])
def energy_report():
    body = request.get_json(force=True, silent=True) or {}
    current = body.get("current")
    limit = body.get("limit")
    if current is None or limit is None:
        return jsonify({"ok": False}), 400

    now = time.time()
    with _energy_lock:
        st = _energy_state
        pc, pl = st["current"], st["limit"]
        changed = (pc is None) or (current != pc) or (limit != pl)

        # Sayfa yenilenmediyse DOM ayni degeri gosterir (bayat okuma). Bu durumda
        # hicbir sey guncellenmez; projeksiyon sabit kalir ve zamani gelince dolar.
        if not changed:
            st["last_update"] = now
            return jsonify({"ok": True, "stale": True})

        # Enerji dustuyse (harcanmissa) yeni dolum donemi
        if pc is not None and current < pc:
            st["notified"] = False
        # Artis: hizi, degerin en son DEGISTIGI andan itibaren hesapla
        elif pc is not None and st.get("changed_at"):
            dt_min = (now - st["changed_at"]) / 60.0
            d_energy = current - pc
            if dt_min > 0.5 and d_energy > 0:
                st["rate_per_min"] = d_energy / dt_min

        st["current"], st["limit"] = current, limit
        st["last_update"] = now
        st["changed_at"] = now

        if current >= limit:
            if not st["notified"]:
                send_tg(f"ENERJI DOLDU! {int(current)}/{int(limit)}")
                st["notified"] = True
            st["projected_full_at"] = now
        else:
            rate = st.get("rate_per_min")
            if rate and rate > 0:
                st["projected_full_at"] = now + ((limit - current) / rate) * 60
                # Tahmin gelecekteyse tekrar bildirime hazir ol
                if current > (pc or 0):
                    st["notified"] = False
            else:
                st["projected_full_at"] = None

    return jsonify({"ok": True})


def bot_loop():
    DEBUG = os.environ.get("DEBUG", "0") == "1"

    # --- ZAMANLAMA (Render Environment'tan degistirilebilir) ---
    JOB_CHECK_INTERVAL = int(os.environ.get("JOB_CHECK_INTERVAL_SEC", "1800"))   # 30 dakika
    # Is ilani filtreleri/esikleri (panelden degistirilebilir). Varsayilanlar ESKI davranisla ayni: mesai >= 3, maas esigi yok,
    # yuzde esigi yok (en yuksek net maas HER degistiginde bildirilir).
    JOB_MIN_OVERTIME = float(os.environ.get("JOB_MIN_OVERTIME", "3"))
    JOB_MIN_NET = float(os.environ.get("JOB_MIN_NET", "0"))
    JOB_RISE_PCT = float(os.environ.get("JOB_RISE_PCT", "0"))
    ITEM_CHECK_INTERVAL = int(os.environ.get("ITEM_CHECK_INTERVAL_SEC", "120"))  # urun kontrol araligi VARSAYILANI (2 dk); urun bazinda panelden degisir
    LOOP_TICK = 30  # ana dongu her 30 saniyede bir "sirasi geldi mi" diye bakar

    # --- FIYAT DUSUS ESIGI (genel varsayilan - urun bazinda ezilebilir) ---
    PRICE_DROP_PERCENT = float(os.environ.get("PRICE_DROP_PERCENT", "5"))

    # --- YAVAS DUSUS (varsayilan KAPALI; panelden urun bazinda acilir) ---
    # Fiyat her kontrolde esigin altinda kalarak adim adim inerse normal alarm hic calismaz. slow_pct > 0 ise fiyat
    # son ~3 saatlik ortalamanin o kadar % altina inince bir kez bildirilir (urun basina en sik SLOW_DROP_COOLDOWN sn'de bir).
    SLOW_DROP_PERCENT = float(os.environ.get("SLOW_DROP_PERCENT", "0"))
    SLOW_DROP_COOLDOWN = int(os.environ.get("SLOW_DROP_COOLDOWN_SEC", "10800"))
    SLOW_REF_TAU = 3 * 3600
    ITEM_TICK = 5   # urun zamanlayicisi (AYRI is parcacigi) 5 sn'de bir "sirasi gelen urun var mi" diye bakar

    # --- MUTLAK "IYI FIYAT" ESIGI (sadece enerji degeri tanimli urunler icin,
    # su an sadece ekmek). CC/enerji orani bu deger VE ALTINA duserse - onceki
    # fiyata gore dusus olsun olmasin - ayri bir "IYI FIYAT" bildirimi atilir.
    # Boylece fiyat hep ayni (dusmeden) iyi kalsa bile kacirilmaz.
    ABS_VALUE_THRESHOLD = float(os.environ.get("ABS_VALUE_THRESHOLD_CC_PER_ENERGY", "0.40"))

    JOB_URL = "https://erepublik.tools/en/marketplace/jobs/0/offers"

    # --- TAKIP EDILECEK URUNLER ---
    # Format: "Etiket|URL|MinMiktar|DususYuzdesi|Enerji,..."
    # (DususYuzdesi opsiyonel - verilmezse PRICE_DROP_PERCENT kullanilir.
    #  Enerji opsiyonel/0 - sadece ekmek gibi enerji karsiligi olan urunlerde
    #  doldurulur; 0 ise mutlak CC/enerji kontrolu yapilmaz.)
    # MinMiktar: bir ilan bu adetten azsa "en dusuk fiyat" hesabina katilmaz.
    # 0 = miktar filtresi yok (ozellikle Ev gibi az adetli satilan urunler icin).
    # Render'da ITEM_WATCH_URLS environment variable'ini bu formatta
    # tanimlarsaniz asagidaki varsayilanlarin YERINE onlar kullanilir - kod
    # degistirmeden yeni urun eklemek/cikarmak icin bu degiskeni kullanin.
    DEFAULT_ITEMS = (
        "Ekmek Q1|https://erepublik.tools/en/marketplace/items/0/1/1/offers|500|10|2,"
        "Ekmek Q2|https://erepublik.tools/en/marketplace/items/0/1/2/offers|500|5|4,"
        "Ekmek Q3|https://erepublik.tools/en/marketplace/items/0/1/3/offers|500|5|6,"
        "Ekmek Q4|https://erepublik.tools/en/marketplace/items/0/1/4/offers|500|5|8,"
        "Ekmek Q5|https://erepublik.tools/en/marketplace/items/0/1/5/offers|500|10|10,"
        "Ekmek Q6|https://erepublik.tools/en/marketplace/items/0/1/6/offers|500|10|12,"
        "Ekmek Q7|https://erepublik.tools/en/marketplace/items/0/1/7/offers|500|10|20,"
        "FRM Hammadde|https://erepublik.tools/en/marketplace/items/0/7/1/offers|50|5|0,"
        "WRM Hammadde|https://erepublik.tools/en/marketplace/items/0/12/1/offers|50|5|0,"
        "HRM Hammadde|https://erepublik.tools/en/marketplace/items/0/17/1/offers|50|15|0,"
        "ARM Hammadde|https://erepublik.tools/en/marketplace/items/0/24/1/offers|50|15|0,"
        "Hava Silahi Q5|https://erepublik.tools/en/marketplace/items/0/23/5/offers|0|5|0,"
        "Silah Q7|https://erepublik.tools/en/marketplace/items/0/2/7/offers|100|10|0,"
        "Bilet Q5|https://erepublik.tools/en/marketplace/items/0/3/5/offers|50|5|0,"
        "Ev Q1|https://erepublik.tools/en/marketplace/items/0/4/1/offers|0|5|0,"
        "Ev Q2|https://erepublik.tools/en/marketplace/items/0/4/2/offers|0|5|0,"
        "Ev Q3|https://erepublik.tools/en/marketplace/items/0/4/3/offers|0|5|0,"
        "Ev Q4|https://erepublik.tools/en/marketplace/items/0/4/4/offers|0|50|0,"
        "Ev Q5|https://erepublik.tools/en/marketplace/items/0/4/5/offers|0|50|0,"
        "Altin (Gold)|https://erepublik.tools/en/marketplace/monetary-market/gold/offers|1|5|0"
    )
    items_raw = os.environ.get("ITEM_WATCH_URLS", DEFAULT_ITEMS)
    ITEM_URLS = {}       # label -> url
    ITEM_MIN_QTY = {}    # label -> minimum miktar
    ITEM_DROP_PCT = {}   # label -> dususte alarm esigi (%)
    ITEM_ENERGY = {}     # label -> enerji karsiligi (0 = yok, mutlak kontrol atlanir)
    # MUTLAK KAR FIYATI (cc): fiyat bu degerin ALTINA inince bildirim gelir (yuzde dususune bakmaz).
    # Hesap: ev basina 8 gunde mesai kazanci 8x7800=62.400 cc + enerji (3.840 enerji / 4000 = 0,96 madalya x 10 gold x 1900 cc = 18.240 cc)
    # => kar-basabas = 80.640 cc (4000 enerji/madalya). Varsayilan KAPALI (bos). Ornek ENV ile ac: ITEM_MAX_PRICE="Ev Q3=85000"
    ITEM_MAX_PRICE = {}
    for _p in os.environ.get("ITEM_MAX_PRICE", "").split(","):
        if "=" in _p:
            _k, _v = _p.rsplit("=", 1)
            try:
                ITEM_MAX_PRICE[_k.strip()] = float(_v)
            except ValueError:
                pass

    def _add_item(label, url, min_qty, drop_pct, energy):
        label = label.strip()
        ITEM_URLS[label] = url.strip()
        try:
            ITEM_MIN_QTY[label] = float(min_qty)
        except (ValueError, TypeError):
            ITEM_MIN_QTY[label] = 0
        try:
            ITEM_DROP_PCT[label] = float(drop_pct)
        except (ValueError, TypeError):
            ITEM_DROP_PCT[label] = PRICE_DROP_PERCENT
        try:
            ITEM_ENERGY[label] = float(energy)
        except (ValueError, TypeError):
            ITEM_ENERGY[label] = 0

    for entry in items_raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split("|")
        if len(parts) == 5:
            _add_item(*parts)
        elif len(parts) == 4:
            label, url, min_qty, drop_pct = parts
            _add_item(label, url, min_qty, drop_pct, 0)
        elif len(parts) == 3:
            label, url, min_qty = parts
            _add_item(label, url, min_qty, PRICE_DROP_PERCENT, 0)
        elif len(parts) == 1 and "=" in parts[0]:
            # Eski format (Etiket=URL) ile geriye donuk uyumluluk
            label, url = parts[0].split("=", 1)
            _add_item(label, url, 0, PRICE_DROP_PERCENT, 0)

    # --- Calisma zamaninda degistirilebilir urun ayarlari (Tampermonkey "Takip" paneli) ---
    # Varsayilanlar yukaridaki env/kod listesinden gelir; panelde degistirilip kaydedilen degerler bunlarin USTUNE biner.
    with _item_cfg_lock:
        _item_default.clear()
        _item_cfg.clear()
        for _lb, _u in ITEM_URLS.items():
            _item_default[_lb] = {
                "url": _u, "enabled": True, "interval": ITEM_CHECK_INTERVAL,
                "drop_pct": ITEM_DROP_PCT.get(_lb, PRICE_DROP_PERCENT), "min_qty": ITEM_MIN_QTY.get(_lb, 0),
                "max_price": ITEM_MAX_PRICE.get(_lb, 0) or 0, "slow_pct": SLOW_DROP_PERCENT, "energy": ITEM_ENERGY.get(_lb, 0),
            }
            _item_cfg[_lb] = dict(_item_default[_lb])
    with _item_cfg_lock:
        _job_default.clear()
        _job_default.update({"enabled": True, "interval": JOB_CHECK_INTERVAL, "min_overtime": JOB_MIN_OVERTIME,
                             "min_net": JOB_MIN_NET, "rise_pct": JOB_RISE_PCT})
        _job_cfg.clear()
        _job_cfg.update(_job_default)
    with _item_cfg_lock:                                  # fabrika varsayilanlarinin anlik goruntusu (kullanici varsayilanlari yuklenmeden once)
        _item_code_default.clear()
        _item_code_default.update({lb: dict(d) for lb, d in _item_default.items()})
        _job_code_default.clear()
        _job_code_default.update(_job_default)
    _watch_cfg_load()

    HDR = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    def parse_number(text):
        """'7,524.00' gibi metinleri float'a cevirir."""
        cleaned = re.sub(r"[^\d.]", "", text.replace(",", ""))
        try:
            return float(cleaned)
        except ValueError:
            return None

    def fetch_table_rows(url):
        """Sayfada 'Link' basligi olan tabloyu bulup her satiri <td> listesi olarak
        dondurur. Bazi urun sayfalarinda (Ekmek gibi kaliteli/islemis urunler) asil
        'Available Offers' tablosundan ONCE, linksiz bir 'En Iyi Fiyat' ozet tablosu
        geliyor - sayfadaki ILK tabloyu almak o ozet tabloyu yakalayip linksiz
        (bos link) sonuc veriyordu. Artik "Link" basligi olan dogru tabloyu ariyoruz.
        """
        resp = requests.get(url, headers=HDR, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        target_table = None
        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True) for th in table.find_all("th")]
            if any("Link" in h for h in headers):
                target_table = table
                break
        if target_table is None:
            target_table = soup.find("table")  # yedek: hicbiri "Link" icermiyorsa ilkini dene

        if not target_table:
            return []
        rows = []
        for tr in target_table.find_all("tr"):
            tds = tr.find_all("td")
            if tds:
                rows.append(tds)
        return rows

    # ---------------- IS ILANLARI ----------------
    # rise_pct = 0 iken: son kontroldeki en yuksek net maas (ESKI davranis). rise_pct > 0 iken: alarm TABAN seviyesi
    # (dususte asagi takip eder, yavas artislar birikir; taban + %rise_pct asilinca bildirir).
    last_top_net_salary = {"value": None}
    job_state = {"gone": False}   # min maas filtresi acikken: filtreye uyan ilan kalmadi mi (yeniden cikinca bildirilir)

    def check_jobs():
        st = _job_status
        try:
            with _item_cfg_lock:
                cfg = dict(_job_cfg)
            rows = fetch_table_rows(JOB_URL)
            if DEBUG:
                print(f"[TANI] Is ilanlari - satir sayisi: {len(rows)}")

            best = None  # (net_salary, name, gross, overtime, link)
            parsed = 0
            cand = 0
            for tds in rows:
                if len(tds) < 6:
                    continue
                name_link = tds[2].find("a")
                name = name_link.get_text(strip=True) if name_link else tds[2].get_text(strip=True)
                gross = parse_number(tds[3].get_text(strip=True))
                net = parse_number(tds[4].get_text(strip=True))
                overtime = tds[5].get_text(strip=True)
                job_link_tag = tds[6].find("a") if len(tds) > 6 else None
                job_link = job_link_tag["href"] if job_link_tag and job_link_tag.has_attr("href") else ""

                if net is None:
                    continue
                parsed += 1
                overtime_num = parse_number(overtime)
                if overtime_num is None or overtime_num < cfg["min_overtime"]:
                    # Mesai esigin altinda olan ilanlari hic degerlendirmeye almiyoruz.
                    continue
                if cfg["min_net"] > 0 and net < cfg["min_net"]:
                    continue  # minimum net maas esiginin altindaki ilanlar hesaba girmez
                cand += 1
                if best is None or net > best[0]:
                    best = (net, name, gross, overtime, job_link)

            st.update(checked_at=time.time(), rows=parsed, candidates=cand, checks=st.get("checks", 0) + 1)
            if not best:
                print("[TANI] Is ilanlari tablosu parse edilemedi (satir bulunamadi).")
                st.update(ok=parsed > 0, error="" if parsed > 0 else "tablo okunamadi", top=None)
                if parsed > 0 and cfg["min_net"] > 0:      # tablo okundu ama filtreye uyan ilan yok: taban sifirlanir
                    last_top_net_salary["value"] = None
                    job_state["gone"] = True
                return

            net_salary, name, gross, overtime, job_link = best
            st.update(ok=True, error="", top={"net": net_salary, "gross": gross, "name": name, "overtime": overtime, "link": job_link})
            if DEBUG:
                print(f"[TANI] En yuksek net maas: {net_salary} ({name})")

            last = last_top_net_salary["value"]
            pct = cfg["rise_pct"]
            kind = None
            if last is None:
                if job_state["gone"] and cfg["min_net"] > 0:
                    kind = "cikti"                          # filtreye uyan ilan yoktu, simdi var
            elif pct <= 0:
                if net_salary != last:
                    kind = "degisti"                        # ESKI davranis: artis ya da dusus fark etmez
            elif last > 0 and net_salary >= last * (1 + pct / 100) - 1e-9:     # kayan nokta payi: tam esikte (90 -> 99, %10) kacirma
                kind = "artis"                              # tabanin en az %pct ustune cikti

            if kind == "degisti":
                msg = (f"IS ILANI DEGISTI!\n"
                       f"Yeni en yuksek net maas: {net_salary:.2f}\n"
                       f"Isveren: {name}\n"
                       f"Brut: {gross:.2f} | Net: {net_salary:.2f}\n"
                       f"Mesai: {overtime}\n"
                       f"Link: {job_link}")
            elif kind == "artis":
                msg = (f"IS ILANI ARTTI!\n"
                       f"Yeni en yuksek net maas: {net_salary:.2f} (%{(net_salary / last - 1) * 100:.1f} artis, esik: %{pct:g})\n"
                       f"Isveren: {name}\n"
                       f"Brut: {gross:.2f} | Net: {net_salary:.2f}\n"
                       f"Mesai: {overtime}\n"
                       f"Link: {job_link}")
            elif kind == "cikti":
                msg = (f"UYGUN IS ILANI CIKTI!\n"
                       f"Net maas: {net_salary:.2f} (min esik: {cfg['min_net']:g})\n"
                       f"Isveren: {name}\n"
                       f"Brut: {gross:.2f} | Net: {net_salary:.2f}\n"
                       f"Mesai: {overtime}\n"
                       f"Link: {job_link}")
            if kind:
                send_tg(msg)
                print(f"IS ILANI ALARMI GONDERILDI: {net_salary}")
                st["last_alert"] = {"kind": kind, "at": time.time(), "net": net_salary}

            if pct <= 0:
                last_top_net_salary["value"] = net_salary    # eski davranis: her kontrolde guncelle
            elif last is None or kind:
                last_top_net_salary["value"] = net_salary    # ilk deger / alarm sonrasi yeni taban
            elif net_salary < last:
                last_top_net_salary["value"] = net_salary    # dususte taban asagi iner; yavas artislar birikir
            job_state["gone"] = False
        except Exception as e:
            print(f"Is ilanlari kontrol hatasi: {e}")
            st.update(checked_at=time.time(), ok=False, error=str(e)[:120])

    # ---------------- URUN FIYATLARI ----------------
    last_lowest_price = {}  # label -> fiyat
    abs_alerted = {}        # label -> en son mutlak-fiyat alarminda bildirilen fiyat
    good_value_state = {}   # label -> su an "iyi fiyat" esigi altinda mi (spam onlemek icin)
    ref_price = {}          # label -> ~3 saatlik ustel ortalama fiyat (yavas dusus referansi)
    ref_ts = {}             # label -> referansin son guncellendigi zaman
    slow_alert_ts = {}      # label -> son yavas-dusus alarminin zamani
    item_last_check = {}    # label -> son kontrol zamani (urun bazinda aralik icin)
    item_sig = {}           # label -> (min_qty,): filtre degisirse eski taban fiyat gecersiz sayilir

    import math

    def _note_alert(label, kind, price):
        _item_status.setdefault(label, {})["last_alert"] = {"kind": kind, "at": time.time(), "price": price}

    def _check_one(label, cfg):
        url = cfg["url"]
        st = _item_status.setdefault(label, {"checks": 0})
        try:
            min_qty = cfg["min_qty"]
            drop_pct_threshold = cfg["drop_pct"]
            sig = (min_qty,)
            if item_sig.get(label) not in (None, sig):       # min adet filtresi degisti: eski taban fiyat yaniltir -> sifirla
                last_lowest_price.pop(label, None)
                ref_price.pop(label, None)
                ref_ts.pop(label, None)
            item_sig[label] = sig
            rows = fetch_table_rows(url)
            if DEBUG:
                print(f"[TANI] {label} - satir sayisi: {len(rows)}, min miktar: {min_qty}")

            best = None  # (price, link, amount)
            for tds in rows:
                if len(tds) < 5:
                    continue
                amount = parse_number(tds[2].get_text(strip=True))
                price = parse_number(tds[3].get_text(strip=True))
                link_tag = tds[4].find("a")
                link = link_tag["href"] if link_tag and link_tag.has_attr("href") else ""

                if price is None:
                    continue
                if min_qty > 0 and (amount is None or amount < min_qty):
                    continue  # cok az miktarli ilanlari yok say
                if best is None or price < best[0]:
                    best = (price, link, amount)

            if not best:
                print(f"[TANI] {label} tablosu parse edilemedi "
                      f"(en az {min_qty} adetlik ilan bulunamadi).")
                st.update(checked_at=time.time(), ok=False, error=f"en az {min_qty:g} adetlik ilan bulunamadi")
                return

            price, link, amount = best
            st.update(price=price, amount=amount, link=link, checked_at=time.time(), ok=True, error="", checks=st.get("checks", 0) + 1)
            if DEBUG:
                print(f"[TANI] {label} en dusuk fiyat: {price} ({amount} adet)")

            sudden_alerted = False
            if label in last_lowest_price:
                baseline = last_lowest_price[label]
                threshold_price = baseline * (1 - drop_pct_threshold / 100)
                if drop_pct_threshold > 0 and baseline > 0 and price <= threshold_price:     # esik 0 = % alarmi kapali
                    drop_pct = (1 - price / baseline) * 100
                    msg = (f"FIYAT DUSTU: {label}\n"
                           f"Onceki en dusuk: {baseline:.2f}\n"
                           f"Yeni en dusuk: {price:.2f} (%{drop_pct:.1f} dusus, esik: %{drop_pct_threshold:.0f})\n"
                           f"Link: {link}")
                    send_tg(msg)
                    print(f"FIYAT ALARMI GONDERILDI: {label} -> {price}")
                    _note_alert(label, "dusus", price)
                    sudden_alerted = True

            # --- YAVAS DUSUS (urun bazinda slow_pct > 0 ise): son ~3 saatlik ortalamanin belirgin altina inildi mi? ---
            slow_pct = cfg.get("slow_pct", 0) or 0
            nowt = time.time()
            ref = ref_price.get(label)
            if (slow_pct > 0 and ref and not sudden_alerted
                    and price <= ref * (1 - slow_pct / 100)
                    and nowt - slow_alert_ts.get(label, 0) > SLOW_DROP_COOLDOWN):
                send_tg(f"YAVAS DUSUS: {label}\n"
                        f"Son ~3 saat ortalamasi: {ref:.2f}\n"
                        f"Simdi en dusuk: {price:.2f} (%{(1 - price / ref) * 100:.1f} altinda, esik: %{slow_pct:.0f})\n"
                        f"Link: {link}")
                print(f"YAVAS DUSUS ALARMI GONDERILDI: {label} -> {price}")
                _note_alert(label, "yavas", price)
                slow_alert_ts[label] = nowt
            if label in ref_price:                       # zaman-bazli ustel ortalama (kontrol sikligindan bagimsiz)
                a = 1 - math.exp(-max(0.0, nowt - ref_ts.get(label, nowt)) / SLOW_REF_TAU)
                ref_price[label] += (price - ref_price[label]) * a
            else:
                ref_price[label] = price
            ref_ts[label] = nowt

            # --- MUTLAK KAR FIYATI ALARMI ---
            max_price = cfg.get("max_price") or None
            if max_price:
                if price <= max_price:
                    prev_alert = abs_alerted.get(label)
                    if prev_alert is None or price <= prev_alert * 0.95:     # ilk kez veya bildirilenden en az %5 daha ucuz
                        send_tg(f"KARLI FIYAT: {label}\n"
                                f"En dusuk: {price:.2f} (kar esigi: {max_price:.0f})\n"
                                f"Link: {link}")
                        print(f"KAR ALARMI GONDERILDI: {label} -> {price}")
                        _note_alert(label, "karli", price)
                        abs_alerted[label] = price
                else:
                    abs_alerted.pop(label, None)                              # esigin ustune cikti: bir sonraki inise hazir

            last_lowest_price[label] = price

            # --- MUTLAK "IYI FIYAT" KONTROLU (sadece enerji degeri tanimli urunlerde) ---
            energy = cfg.get("energy", 0) or 0
            if energy > 0:
                value_ratio = price / energy
                was_good = good_value_state.get(label, False)
                is_good = value_ratio <= ABS_VALUE_THRESHOLD

                if is_good and not was_good:
                    msg = (f"IYI FIYAT: {label}\n"
                           f"Fiyat: {price:.2f} | Enerji: {energy:.0f} | "
                           f"Oran: {value_ratio:.3f} CC/enerji (esik: {ABS_VALUE_THRESHOLD:.2f})\n"
                           f"Link: {link}")
                    send_tg(msg)
                    print(f"IYI FIYAT ALARMI GONDERILDI: {label} -> {value_ratio:.3f}")
                    _note_alert(label, "iyi", price)

                good_value_state[label] = is_good
        except Exception as e:
            print(f"{label} kontrol hatasi: {e}")
            st.update(checked_at=time.time(), ok=False, error=str(e)[:120])

    def check_items():
        """Sirasi gelen urunleri (urun bazinda aralik) kontrol eder. Ayri is parcaciginda calisir: erepublik.tools yavaslasa
        bile ana dongu (enerji, altin hatirlaticisi, is ilanlari) etkilenmez."""
        import math  # noqa: F401  (yavas dusus ustel ortalamasi icin)
        _item_hb[0] = time.time()
        for label in list(ITEM_URLS):
            with _item_cfg_lock:
                cfg = dict(_item_cfg.get(label) or {})
            if not cfg or not cfg.get("enabled", True):
                continue
            if time.time() - item_last_check.get(label, 0) < cfg["interval"]:
                continue
            item_last_check[label] = time.time()
            _check_one(label, cfg)

    # ---------------- ANA DONGU ----------------
    send_tg("Market Watcher Botu Baslatildi!")
    print("Bot baslatildi ve Telegram'a bilgi mesaji gonderildi.")

    def _item_worker():
        while True:
            try:
                check_items()
            except Exception as e:
                print(f"[TAKIP] zamanlayici hatasi: {e}")
            time.sleep(ITEM_TICK)

    _item_step_ref[0] = check_items      # (test icin) tek bir zamanlama turunu dis dunyadan calistirabilmek
    threading.Thread(target=_item_worker, daemon=True).start()
    print(f"[TAKIP] {len(ITEM_URLS)} urun, varsayilan aralik {ITEM_CHECK_INTERVAL} sn; ayarlar /watch-config ile degistirilebilir.")

    last_job_check = 0
    last_item_check = 0
    last_error_alert_time = 0
    ERROR_ALERT_COOLDOWN = 1800  # ayni hata tekrar tekrar spam atmasin diye en az 30dk ara

    # --- ALTIN SABAH HATIRLATICISI ---
    # Turkiye saatiyle (UTC+3, DST yok) 09:45 ve 10:01'de "10 gold al" hatirlatmasi.
    # Render sunucusu UTC calisir, o yuzden hedef saatleri UTC'ye ceviriyoruz:
    # 09:45 TR = 06:45 UTC, 10:01 TR = 07:01 UTC.
    GOLD_REMINDER_TIMES_UTC = [(6, 45), (7, 1)]
    last_gold_reminder_date = {t: None for t in GOLD_REMINDER_TIMES_UTC}

    while True:
        try:
            now = time.time()

            with _item_cfg_lock:
                _jc = dict(_job_cfg)
            if _jc["enabled"] and now - last_job_check >= _jc["interval"]:
                check_jobs()
                last_job_check = now

            # (urun kontrolu artik AYRI is parcaciginda: asagidaki _item_worker)

            # --- Enerji tahmini: dolma zamani geldiyse (tarayici acik olmasa bile) ---
            with _energy_lock:
                proj = _energy_state.get("projected_full_at")
                if proj and not _energy_state.get("notified") and now >= proj:
                    limit = _energy_state.get("limit")
                    send_tg(f"ENERJI DOLDU (tahmini)! ~{int(limit) if limit else '?'} enerji")
                    _energy_state["notified"] = True

            # --- Altin sabah hatirlaticisi ---
            nowutc = time.gmtime(now)
            today_str = time.strftime("%Y-%m-%d", nowutc)
            for (hh, mm) in GOLD_REMINDER_TIMES_UTC:
                if nowutc.tm_hour == hh and nowutc.tm_min == mm and last_gold_reminder_date[(hh, mm)] != today_str:
                    send_tg("ALTIN HATIRLATICI\nSabah saatleri genelde daha ucuz oluyor - 10 gold almayi unutma!")
                    last_gold_reminder_date[(hh, mm)] = today_str

            time.sleep(LOOP_TICK)
        except Exception as e:
            print(f"Ana dongu hatasi: {e}")
            now = time.time()
            if now - last_error_alert_time > ERROR_ALERT_COOLDOWN:
                send_tg(f"MARKET WATCHER HATA!\nAna dongude beklenmeyen hata: {e}\nBot calismaya devam ediyor ama kontrol etmek isteyebilirsiniz.")
                last_error_alert_time = now
            time.sleep(30)


# ============ PAZAR HAREKETI + ULKE TARAMA (erepublik.tools JSON API) ============
# 1) Global ve "izlenen" ulke defterleri sik aralikla alinir; iki goruntu arasindaki farktan
#    satis tahmini cikarilir (min = adedi azalan teklifler = kesin alim,
#    max = min + gorunur aralikta kaybolan teklifler = alindi VEYA iptal).
# 2) Diger tum ulkeler yavas yavas taranir (sadece en ucuz fiyat + ust uste ortalama).
# 3) Hangi ulkelerin izlenecegini Tampermonkey paneli /market-watch ile bildirir.
# 4) Kesin alimlar FIYAT ARALIGINA gore de tutulur (%1'lik dilimler): istemci "kârli fiyatlardan kac adet satildi"yi
#    hesaplar; yuksek fiyat ama alici yok durumu (tuzak) boyle ayirt edilir.
# Veri sakligi sinirli: 12 saat 10 dk'lik, 7 gun saatlik, 30 gun gunluk TOPLAM; sonra silinir.
# Render ENV (hepsi opsiyonel):
#   ACTIVITY_ENABLED=1, ACTIVITY_INTERVAL_SEC=180 (global), WATCH_INTERVAL_SEC=600 (izlenen ulkeler),
#   MAX_WATCH=60, SCAN_ENABLED=1, SCAN_GAP_SEC=8 (taramada istekler arasi sn),
#   REQ_COST_SEC=2.5 (tek istegin ortalama maliyeti), WATCH_UTIL=0.75 (izlemeye ayrilacak zaman payi; kalani tarama icin),
#   ACTIVITY_ITEMS="7:1,12:1,17:1,24:1,4:1,4:2,4:3,23:5,2:7", SCAN_COUNTRIES="1,9,10,...", ASK_MIN_UNITS=10
import math
import json as _json
import gzip
import base64
import hashlib

# ---- BULUT YEDEK (GitHub Gist) ----------------------------------------------------------------------
# Render ucretsiz planda /tmp her yeniden baslatma/deploy'da silinir (hareket verisi ve defter gider).
# GIST_ID + GIST_TOKEN tanimliysa dosyalar (sikistirilmis) gizli bir Gist'e yedeklenir; sunucu acilirken yerel dosya
# yoksa Gist'ten geri yuklenir. Kurulum: gist.github.com'da GIZLI bir gist ac (herhangi bir dosya), URL'deki kodu GIST_ID yap;
# GitHub > Settings > Developer settings > Personal access tokens (classic) > sadece "gist" yetkisiyle token olustur -> GIST_TOKEN.
# CLOUD_BACKUP_SEC=600 (en sik bu kadar sn'de bir yedek).
GIST_ID = os.environ.get("GIST_ID", "").strip()
GIST_TOKEN = os.environ.get("GIST_TOKEN", "").strip()
CLOUD_BACKUP_SEC = max(120, int(os.environ.get("CLOUD_BACKUP_SEC", "600")))
LICENSE_FILE = os.environ.get("LICENSE_FILE", "/tmp/ultimate_licenses.json")
CLOUD_NAMES = {"ACT": "market_activity.json.gz.b64", "LEDGER": "erp_ledger.json.gz.b64", "WATCH": "watch_cfg.json.gz.b64", "RW": "rw_state.json.gz.b64", "LICENSE": "ultimate_licenses.json.gz.b64"}
RW_FILE = os.environ.get("RW_FILE", "/tmp/rw_state.json")
_cloud_last = [0.0]
_cloud_hash = {}
_cloud_busy = threading.Lock()


def _cloud_headers():
    return {"Authorization": f"Bearer {GIST_TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "erep-bot"}


def _cloud_restore(path, name):
    """Yerel dosya yoksa Gist'ten geri yukler. Basarisizlikta sessizce gecer."""
    if not (GIST_ID and GIST_TOKEN) or os.path.exists(path):
        return
    try:
        r = requests.get(f"https://api.github.com/gists/{GIST_ID}", headers=_cloud_headers(), timeout=30)
        if r.status_code != 200:
            print(f"[YEDEK] gist okunamadi: {r.status_code}")
            return
        f = (r.json().get("files") or {}).get(name)
        if not f:
            return
        content = f.get("content")
        if f.get("truncated") or content is None:
            content = requests.get(f["raw_url"], headers=_cloud_headers(), timeout=60).text
        raw = gzip.decompress(base64.b64decode(content))
        with open(path, "wb") as fh:
            fh.write(raw)
        print(f"[YEDEK] {name} gist'ten geri yuklendi ({len(raw)//1024} KB).")
    except Exception as e:
        print(f"[YEDEK] geri yukleme hatasi: {e}")


def _cloud_upload():
    try:
        files = {}
        for key, path in (("ACT", ACT_FILE), ("LEDGER", LEDGER_FILE), ("WATCH", WATCH_CFG_FILE), ("RW", RW_FILE), ("LICENSE", LICENSE_FILE)):
            if not os.path.exists(path):
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            h = hashlib.md5(raw).hexdigest()
            if _cloud_hash.get(key) == h:
                continue
            files[CLOUD_NAMES[key]] = {"content": base64.b64encode(gzip.compress(raw, 6)).decode()}
            _cloud_hash[key] = h
        if not files:
            return
        r = requests.patch(f"https://api.github.com/gists/{GIST_ID}", headers=_cloud_headers(), json={"files": files}, timeout=90)
        if r.status_code != 200:
            for key in ("ACT", "LEDGER", "WATCH", "RW", "LICENSE"):
                _cloud_hash.pop(key, None)                  # basarisiz: bir sonraki turda yeniden dene
            print(f"[YEDEK] yukleme basarisiz: {r.status_code} {r.text[:120]}")
        else:
            print(f"[YEDEK] gist'e yedeklendi: {', '.join(files)}")
    except Exception as e:
        _cloud_hash.clear()
        print(f"[YEDEK] yukleme hatasi: {e}")
    finally:
        _cloud_busy.release()


def _cloud_backup_async(force=False):
    """Kayit sonrasi cagrilir; en sik CLOUD_BACKUP_SEC'de bir, ayri is parcaciginda yukler (tarama yavaslamaz)."""
    if not (GIST_ID and GIST_TOKEN):
        return
    now = time.time()
    if not force and now - _cloud_last[0] < CLOUD_BACKUP_SEC:
        return
    if not _cloud_busy.acquire(blocking=False):
        return
    _cloud_last[0] = now
    threading.Thread(target=_cloud_upload, daemon=True).start()


def _rw_persist():
    """RW durumunu dosyaya yazar ve Gist'e yedekler (Render yeniden baslayinca kaybolmasin)."""
    try:
        with _rw_state_lock:
            data = _json.dumps(_rw_state, ensure_ascii=False)
        tmp = RW_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, RW_FILE)
        _cloud_backup_async(force=True)
    except Exception as e:
        print(f"[RW] durum kaydedilemedi: {e}")


def _rw_load():
    """Acilista once Gist'ten (yerel dosya yoksa) geri yukler, sonra RW durumunu okur."""
    try:
        _cloud_restore(RW_FILE, CLOUD_NAMES["RW"])
        if not os.path.exists(RW_FILE):
            return
        with open(RW_FILE, encoding="utf-8") as fh:
            d = _json.load(fh)
        with _rw_state_lock:
            for k in ("alerted", "history", "cycles", "occ", "dbg"):
                if isinstance(d.get(k), dict):
                    _rw_state[k] = d[k]
            _rw_state["bootstrapped"] = bool(d.get("bootstrapped"))
        print(f"[RW] durum yuklendi: {len(_rw_state['cycles'])} bolge zinciri.")
    except Exception as e:
        print(f"[RW] durum yuklenemedi: {e}")


_rw_load()
_cloud_restore(LICENSE_FILE, CLOUD_NAMES["LICENSE"])
_license_load()

ACT_ENABLED = os.environ.get("ACTIVITY_ENABLED", "1") == "1"
ACT_API = "https://service.erepublik.tools/api/v1/market/item/{c}/{i}/{q}"
ACT_INTERVAL = max(120, int(os.environ.get("ACTIVITY_INTERVAL_SEC", "180")))
WATCH_INTERVAL = max(300, int(os.environ.get("WATCH_INTERVAL_SEC", "600")))
MAX_WATCH = max(1, int(os.environ.get("MAX_WATCH", "60")))
REQ_COST = max(1.0, float(os.environ.get("REQ_COST_SEC", "2.5")))     # dongu 1,5 sn bekler + HTTP suresi
WATCH_UTIL = min(0.95, max(0.3, float(os.environ.get("WATCH_UTIL", "0.75"))))
SCAN_ENABLED = os.environ.get("SCAN_ENABLED", "1") == "1"
SCAN_GAP = max(3, int(os.environ.get("SCAN_GAP_SEC", "8")))
ASK_MIN_UNITS = int(os.environ.get("ASK_MIN_UNITS", "10"))      # bilinmeyen urunler icin varsayilan
# Urun basina "en ucuz teklif" sayilmak icin gereken en az adet (tek-iki adetlik toz teklifler hammaddede yok sayilir,
# ev/hava silahi gibi az adetli urunlerde 1 adetlik teklif de gercek tekliftir). ENV: ASK_MIN_MAP="7:1=10,4:1=1"
ASK_MIN_MAP = {"7:1": 10, "12:1": 10, "17:1": 10, "24:1": 10, "4:1": 1, "4:2": 1, "4:3": 1, "23:5": 1, "2:7": 5}
for _kv in os.environ.get("ASK_MIN_MAP", "").split(","):
    if "=" in _kv:
        _k, _v = _kv.split("=", 1)
        try:
            ASK_MIN_MAP[_k.strip()] = int(_v)
        except ValueError:
            pass
ACT_ITEMS = [x.strip() for x in os.environ.get(
    "ACTIVITY_ITEMS", "7:1,12:1,17:1,24:1,4:1,4:2,4:3,23:5,2:7").split(",") if x.strip()]
SCAN_COUNTRIES = [x.strip() for x in os.environ.get(
    "SCAN_COUNTRIES",
    "1,9,10,11,12,13,14,15,23,24,26,27,28,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,47,48,49,"
    "51,52,54,55,56,57,58,59,61,63,64,65,66,67,68,69,70,71,72,73,74,75,76,77,78,79,80,81,82,83,84,"
    "164,165,166,167,168,169,170").split(",") if x.strip()]
ACT_FILE = os.environ.get("ACTIVITY_FILE", "/tmp/market_activity.json")
ACT_WINDOW = 30            # API en ucuz 30 teklifi donduruyor
FINE_SEC, FINE_KEEP = 600, 12 * 3600
HOUR_KEEP, DAY_KEEP = 7 * 86400, 30 * 86400
_act = {}                  # "ulke:sanayi:kalite" -> durum
_scan = {}                 # "ulke:sanayi:kalite" -> {"ts","ask","ema","n"}
_watch = {"countries": [], "skip": [], "all": [], "ts": 0.0}
_act_lock = threading.Lock()
_act_pause_until = 0.0
_act_stats = {"global_ok": 0, "global_err": 0, "country_ok": 0, "country_err": 0,
              "last_err": "", "last_err_key": "", "last_ok_ts": 0.0}


def _stat(key, ok, err=""):
    kind = "global" if key.startswith("0:") else "country"
    with _act_lock:
        _act_stats[f"{kind}_{'ok' if ok else 'err'}"] += 1
        if ok:
            _act_stats["last_ok_ts"] = time.time()
        else:
            _act_stats["last_err"] = str(err)[:160]
            _act_stats["last_err_key"] = key


HIST_LN = math.log(1.01)      # fiyat dilimi: %1'lik (logaritmik); istemci 1.01**dilim ile fiyati geri kurar


def _bin(price):
    return int(round(math.log(price) / HIST_LN))


def _new_b():
    return {"v": [0.0] * 6, "h": {}}   # v=[kesin adet, kaybolan adet, yeni ilan, kesin deger, kaybolan deger, alim olayi sayisi]; h={dilim:[kesin, kaybolan, muhtemel alim (kaybolanin alinmis olma ihtimali yuksek kismi)]}


def _b_add(dst, src, cap=None):
    for i in range(len(src["v"])):
        dst["v"][i] += src["v"][i]
    for k, x in src["h"].items():
        d = dst["h"].setdefault(k, [0.0, 0.0, 0.0])
        while len(d) < 3:
            d.append(0.0)
        for i in range(min(3, len(x))):                                # eski kovalar 2 elemanlidir
            d[i] += x[i]
    if cap is not None and len(dst["h"]) > cap:       # boyut sabit kalsin: en kucuk hacimli dilimleri at (0 = hepsini at)
        dst["h"] = dict(sorted(dst["h"].items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:cap])


def _act_compact(st, ts):
    """Eski ince kovalari saatliğe, eski saatlikleri gunluge katlar; en eskiyi siler (boyut sabit kalsin)."""
    lo = int((ts - FINE_KEEP) // FINE_SEC)
    for k in [k for k in st["fine"] if int(k) < lo]:
        _b_add(st["hour"].setdefault(str(int(k) * FINE_SEC // 3600), _new_b()), st["fine"].pop(k), 16)
    lo = int((ts - HOUR_KEEP) // 3600)
    for k in [k for k in st["hour"] if int(k) < lo]:
        _b_add(st["day"].setdefault(str(int(k) * 3600 // 86400), _new_b()), st["hour"].pop(k), 0)      # 7 gunden eski fiyat dilimleri kullanilmaz: yalniz toplamlar kalir
    lo = int((ts - DAY_KEEP) // 86400)
    for k in [k for k in st["day"] if int(k) < lo]:
        del st["day"][k]


def _act_apply(key, offers, ts, interval):
    """Yeni goruntuyu oncekiyle karsilastirip kovaya yazar. Saf fonksiyon (test edilebilir)."""
    cur = {}
    for o in offers:
        try:
            cur[int(o["id"])] = (float(o["amount"]), float(o["gross"]))
        except (KeyError, TypeError, ValueError):
            continue
    with _act_lock:
        st = _act.setdefault(key, {"prev": None, "prev_ts": 0.0, "first_ts": ts, "snaps": 0,
                                   "interval": interval, "fine": {}, "hour": {}, "day": {}, "top": None})
        st["interval"] = interval
        # EN UCUZ teklif (urune ozgu "toz" siniri uzerindeki en dusuk fiyat): degismeden ne kadar suredir duruyor?
        # Alicilar once en ucuzu alir; en ucuz teklif saatlerdir ayni adetle duruyorsa o fiyattan alici yok demektir.
        minu, best = _ask_min(key), None
        for oid, (amt, g) in cur.items():
            if g > 0 and (best is None or (amt < minu, g) < (best[1] < minu, best[2])):
                best = (oid, amt, g)
        old = st.get("top")
        if best is None:
            st["top"] = None
        elif not (old and old["id"] == best[0] and abs(old["amt"] - best[1]) < 1e-9):
            st["top"] = {"id": best[0], "amt": best[1], "g": best[2], "since": ts}     # yeni teklif ya da adedi azaldi (alim oldu)
        prev, prev_ts = st["prev"], st["prev_ts"]
        if prev and 0 < ts - prev_ts <= interval * 3:
            cur_max = float("inf") if len(cur) < ACT_WINDOW else max(g for _, g in cur.values())
            prev_max = float("inf") if len(prev) < ACT_WINDOW else max(g for _, g in prev.values())
            b = _new_b()
            # ALIM TAHMINI: alicilar en ucuzdan alir. Kaybolan bir teklifin fiyati, DEGISMEDEN kalan en ucuz teklifin fiyatindan
            # dusukse (ya da esitse) buyuk ihtimalle alinmistir; ucuzu atlayip pahaliyi alan olmaz. Ayni adetle yeniden ilan
            # edilmis (fiyat degistirme) teklifler iptal sayilir. Ikisi de tutucu: suphede alim sayilmaz.
            untouched = [g0 for oid0, (amt0, g0) in prev.items() if g0 > 0 and oid0 in cur and cur[oid0][0] >= amt0 - 1e-9]
            floor_u = min(untouched) if untouched else float("inf")
            new_amts = [a0 for oid0, (a0, g0) in cur.items() if oid0 not in prev]
            for oid, (amt, g) in prev.items():
                c = cur.get(oid)
                if c is not None:
                    if c[0] < amt and g > 0:
                        d = amt - c[0]
                        b["v"][0] += d; b["v"][3] += d * g; b["v"][5] += 1
                        b["h"].setdefault(str(_bin(g)), [0.0, 0.0, 0.0])[0] += d    # kesin alim, bu fiyat diliminde
                elif g <= cur_max and g > 0:
                    b["v"][1] += amt; b["v"][4] += amt * g
                    hb = b["h"].setdefault(str(_bin(g)), [0.0, 0.0, 0.0])
                    hb[1] += amt                                                       # alindi VEYA iptal
                    rep_i = next((i for i, a0 in enumerate(new_amts) if abs(a0 - amt) < 1e-9), None)
                    if rep_i is not None:
                        new_amts.pop(rep_i)                                            # ayni adetle yeniden ilan: fiyat degistirme, alim degil
                    elif g <= floor_u + 1e-9:
                        hb[2] += amt                                                   # ucuzlar da gitmis: buyuk ihtimalle alindi
                # g > cur_max: pencereden fiyat yuzunden dustu, sayilmaz
            for oid, (amt, g) in cur.items():
                if oid not in prev and g <= prev_max:
                    b["v"][2] += amt
            _b_add(st["fine"].setdefault(str(int(ts // FINE_SEC)), _new_b()), b, 8)
        st["prev"], st["prev_ts"] = cur, ts
        st["snaps"] += 1
        _act_compact(st, ts)


def _ask_of(offers, minu=None):
    minu = ASK_MIN_UNITS if minu is None else minu
    best = anyp = None
    for o in offers:
        try:
            amt, g = float(o["amount"]), float(o["gross"])
        except (KeyError, TypeError, ValueError):
            continue
        if anyp is None or g < anyp:
            anyp = g
        if amt >= minu and (best is None or g < best):
            best = g
    return best if best is not None else anyp


def _scan_update(key, offers, ts):
    ask = _ask_of(offers, _ask_min(key))
    n = len(offers)
    with _act_lock:
        s = _scan.get(key)
        if s is None:
            _scan[key] = {"ts": ts, "ask": ask, "ema": ask, "n": n}
            return
        if ask is not None:
            if s.get("ema") is None:
                s["ema"] = ask
            else:   # 24 saatlik zaman-tabanli ustel ortalama
                a = 1 - math.exp(-max(0.0, ts - s["ts"]) / 86400.0)
                s["ema"] += (ask - s["ema"]) * a
        s.update(ts=ts, ask=ask, n=n)


def _sum_window(st, now, hrs, want_hist=False):
    lo = now - hrs * 3600
    v, h, hours = [0.0] * 6, {}, set()
    for tier, size in (("fine", FINE_SEC), ("hour", 3600), ("day", 86400)):
        for k, b in st[tier].items():
            start = int(k) * size
            if start >= lo:
                for i in range(len(b["v"])):
                    v[i] += b["v"][i]
                if b["v"][0] > 0 and tier != "day":
                    hours.add(start // 3600)                # satis gorulen farkli saat sayisi (tek seferlik iri alim ayirt edilsin)
                if want_hist:
                    for bk, x in b["h"].items():
                        d = h.setdefault(bk, [0.0, 0.0, 0.0])
                        for i in range(min(3, len(x))):
                            d[i] += x[i]
    return v, h, len(hours)


def _act_summary(now):
    out = {}
    with _act_lock:
        for key, st in _act.items():
            s = _scan.get(key) or {}
            res = {"snaps": st["snaps"], "first_ts": st["first_ts"], "last_ts": st["prev_ts"],
                   "interval": st["interval"], "ask": s.get("ask"), "ema": s.get("ema"), "n": s.get("n")}
            for label, hrs in (("h1", 1), ("h6", 6), ("h24", 24), ("d7", 168), ("d30", 720)):
                want = label in ("h6", "h24", "d7")
                (p, g, l, pv, gv, nev), hist, ha = _sum_window(st, now, hrs, want)
                w = {"min": round(p, 1), "max": round(p + g, 1), "listed": round(l, 1),
                     "hours": round(min(hrs, max(0.0, (now - st["first_ts"]) / 3600.0)), 2),
                     "avg_p": round(pv / p, 4) if p > 0 else None,
                     "avg_all": round((pv + gv) / (p + g), 4) if (p + g) > 0 else None, "ha": ha, "n": int(nev)}
                if want:
                    w["hist"] = {k: [round(x[0], 1), round(x[1], 1), round(x[2], 1)] for k, x in hist.items() if x[0] + x[1] >= 0.5}
                res[label] = w
            t = st.get("top")
            res["top"] = {"g": t["g"], "amt": t["amt"], "age_h": round((now - t["since"]) / 3600.0, 2)} if t else None
            out[key] = res
    return out


def _act_save():
    try:
        with _act_lock:
            data = {"v": 3, "watch": dict(_watch), "scan": dict(_scan),
                    "act": {k: {"prev": {str(i): list(v) for i, v in (st["prev"] or {}).items()},
                                "prev_ts": st["prev_ts"], "first_ts": st["first_ts"], "snaps": st["snaps"],
                                "interval": st["interval"], "fine": st["fine"], "hour": st["hour"],
                                "day": st["day"], "top": st.get("top")} for k, st in _act.items()}}
        tmp = ACT_FILE + ".tmp"
        with open(tmp, "w") as f:
            _json.dump(data, f)
        os.replace(tmp, ACT_FILE)
        _cloud_backup_async()
    except Exception as e:
        print(f"[HAREKET] kayit hatasi: {e}")


def _act_load():
    try:
        _cloud_restore(ACT_FILE, CLOUD_NAMES["ACT"])
        with open(ACT_FILE) as f:
            data = _json.load(f)
        if data.get("v") not in (2, 3):
            return
        with _act_lock:
            _watch.update(data.get("watch") or {})
            _scan.update(data.get("scan") or {})
            for k, st in (data.get("act") or {}).items():
                _act[k] = {"prev": {int(i): tuple(v) for i, v in st["prev"].items()},
                           "prev_ts": st["prev_ts"], "first_ts": st["first_ts"], "snaps": st["snaps"],
                           "interval": st.get("interval", ACT_INTERVAL),
                           "fine": _fix_b(st["fine"]), "hour": _fix_b(st["hour"]), "day": _fix_b(st["day"]), "top": st.get("top")}
        print(f"[HAREKET] diskten yuklendi: {len(_act)} defter, {len(_scan)} tarama kaydi.")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[HAREKET] yukleme hatasi: {e}")


def _ask_min(key):
    return ASK_MIN_MAP.get(key.split(":", 1)[1], ASK_MIN_UNITS)


def _fix_b(d):
    out = {}
    for k, b in d.items():
        b = b if isinstance(b, dict) else {"v": list(b), "h": {}}   # eski liste kovalar
        b["v"] = list(b["v"]) + [0.0] * (6 - len(b["v"]))             # eski kovalar: alim-olayi sayaci yoktu
        out[k] = b
    return out


def _watch_interval(n_countries):
    """Izlenen ulke sayisi arttikca aralik otomatik uzar: tek is parcacigi tum istekleri yetistirebilsin,
    uzun gecikme satis tahminini bozmasin. 10 ulkede = WATCH_INTERVAL (600 sn), 60 ulkede ~ 27 dk."""
    n_keys = n_countries * len(ACT_ITEMS)
    glob = len(ACT_ITEMS) * REQ_COST / ACT_INTERVAL              # global defterlerin kapladigi zaman payi
    free = max(0.2, WATCH_UTIL - glob)
    return max(WATCH_INTERVAL, int(n_keys * REQ_COST / free))


def _act_tracked():
    out = [(f"0:{it}", ACT_INTERVAL) for it in ACT_ITEMS]
    with _act_lock:
        ws = list(_watch["countries"])[:MAX_WATCH]
    itv = _watch_interval(len(ws))
    for c in ws:
        out += [(f"{c}:{it}", itv) for it in ACT_ITEMS]
    return out


def _scan_keys():
    with _act_lock:
        skip = set(_watch["skip"]) | set(_watch["countries"]) | {"0"}
        extra = [c for c in (_watch.get("all") or []) if c not in SCAN_COUNTRIES]
    return [f"{c}:{it}" for c in (SCAN_COUNTRIES + extra) if c not in skip for it in ACT_ITEMS]


def _act_fetch(key, hdr):
    """Tek defter ceker. Basarisizlikta None; 403/429/5xx'te 5 dk mola verir."""
    global _act_pause_until
    c, i, q = key.split(":")
    try:
        r = requests.get(ACT_API.format(c=c, i=i, q=q), headers=hdr, timeout=15)
        if r.status_code in (403, 429, 500, 502, 503):
            _act_pause_until = time.time() + 300
            print(f"[HAREKET] {key} HTTP {r.status_code} - 5 dk mola")
            _stat(key, False, f"HTTP {r.status_code}")
            return None
        r.raise_for_status()
        d = r.json()
        if d.get("status") != "ok":
            _stat(key, False, f"status={d.get('status')}")
            return None
        _stat(key, True)
        return d.get("offers") or []
    except Exception as e:
        print(f"[HAREKET] {key} hatasi: {e}")
        _stat(key, False, e)
        return None


def _act_loop():
    hdr = {"Accept": "application/json, text/plain, */*", "Referer": "https://erepublik.tools/",
           "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    _act_load()
    due, scan_idx, last_scan, last_save = {}, 0, 0.0, time.time()
    while True:
        try:
            now = time.time()
            if now >= _act_pause_until:
                pick = None
                for key, itv in _act_tracked():
                    d = due.get(key, 0.0)
                    if d <= now and (pick is None or d < pick[2]):
                        pick = (key, itv, d)
                if pick:
                    key, itv, _ = pick
                    offers = _act_fetch(key, hdr)
                    due[key] = time.time() + itv
                    if offers is not None:
                        t = time.time()
                        _act_apply(key, offers, t, itv)
                        _scan_update(key, offers, t)
                elif SCAN_ENABLED and now - last_scan >= SCAN_GAP:
                    keys = _scan_keys()
                    if keys:
                        scan_idx %= len(keys)
                        offers = _act_fetch(keys[scan_idx], hdr)
                        scan_idx += 1
                        if offers is not None:
                            _scan_update(keys[scan_idx - 1], offers, time.time())
                    last_scan = time.time()
            if time.time() - last_save > 600:
                _act_save()
                last_save = time.time()
        except Exception as e:
            print(f"[HAREKET] dongu hatasi: {e}")
        time.sleep(1.5)


@app.route('/market-activity')
def market_activity():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    with _act_lock:
        stats = dict(_act_stats)
    return jsonify({"now": time.time(), "items": _act_summary(time.time()), "stats": stats})


@app.route('/market-scan')
def market_scan():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    with _act_lock:
        data = {k: dict(v) for k, v in _scan.items()}
        stats = dict(_act_stats)
    return jsonify({"now": time.time(), "scan": data, "gap": SCAN_GAP,
                    "keys": len(_scan_keys()) if SCAN_ENABLED else 0, "stats": stats})


@app.route('/market-watch', methods=['GET', 'POST'])
def market_watch():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    if request.method == 'POST':
        body = request.get_json(force=True, silent=True) or {}

        def ids(v, cap):
            out = []
            for x in (v or [])[:cap]:
                try:
                    s = str(int(x))
                except (TypeError, ValueError):
                    continue
                if s not in out and int(s) > 0:
                    out.append(s)
            return out
        with _act_lock:
            _watch["countries"] = ids(body.get("countries"), MAX_WATCH)
            _watch["skip"] = ids(body.get("skip"), 100)
            if body.get("all") is not None:
                _watch["all"] = ids(body.get("all"), 300)      # oyundaki TUM ulkeler: SCAN_COUNTRIES'te olmayanlar da taranir
            _watch["ts"] = time.time()
        _act_save()
    with _act_lock:
        snap = dict(_watch)
    n_scan = len(_scan_keys()) if SCAN_ENABLED else 0              # kilit dışında (kilit yeniden girilemez)
    return jsonify(dict(snap, max=MAX_WATCH, interval=_watch_interval(min(len(snap["countries"]), MAX_WATCH)), scan_keys=n_scan))


if ACT_ENABLED:
    threading.Thread(target=_act_loop, daemon=True).start()


# ============ DEFTER MERKEZI (cihazlar/tarayicilar arasi esitleme) ============
# Tampermonkey maliyet defteri (parti listesi + toplam istatistikler; kucuk bir JSON) burada TEK kopya olarak
# tutulur; boylece farkli tarayici/cihazlar ayni defteri gorur. Pazardan yakalanan alislar da once buraya
# yazilir (/ledger/buy), hangi cihaz depoyu once acarsa deftere isler.
# Render ucretsiz planda disk silinebilir: bu yuzden her istemci defterin YEREL kopyasini da saklar ve
# sunucu bos donerse kendi kopyasini geri yukler. Sunucuda ham gecmis tutulmaz, tek bir guncel defter durur.
LEDGER_FILE = os.environ.get("LEDGER_FILE", "/tmp/erp_ledger.json")
LEDGER_MAX_BYTES = 400 * 1024
LEDGER_MAX_BUYS = 300
_ledger = {"version": 0, "ledger": None, "buys": []}
_ledger_lock = threading.Lock()


def _ledger_save():
    try:
        tmp = LEDGER_FILE + ".tmp"
        with open(tmp, "w") as f:
            _json.dump(_ledger, f)
        os.replace(tmp, LEDGER_FILE)
        _cloud_backup_async()
    except Exception as e:
        print(f"[DEFTER] kayit hatasi: {e}")


def _ledger_load():
    try:
        _cloud_restore(LEDGER_FILE, CLOUD_NAMES["LEDGER"])
        with open(LEDGER_FILE) as f:
            d = _json.load(f)
        with _ledger_lock:
            _ledger.update(version=int(d.get("version", 0)), ledger=d.get("ledger"), buys=list(d.get("buys") or []))
        print(f"[DEFTER] diskten yuklendi: surum {_ledger['version']}, {len(_ledger['buys'])} bekleyen alis.")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[DEFTER] yukleme hatasi: {e}")


_ledger_load()


@app.route('/ledger', methods=['GET', 'PUT'])
def ledger_endpoint():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    if request.method == 'GET':
        with _ledger_lock:
            return jsonify(dict(_ledger))
    body = request.get_json(force=True, silent=True) or {}
    data = body.get("ledger")
    if not isinstance(data, dict):
        return jsonify({"error": "ledger gerekli"}), 400
    if len(_json.dumps(data)) > LEDGER_MAX_BYTES:
        return jsonify({"error": "defter cok buyuk"}), 413
    try:
        base = int(body.get("base_version", -1))
    except (TypeError, ValueError):
        base = -1
    with _ledger_lock:
        if base != _ledger["version"]:          # baska cihaz araya girdi: istemci yeniden ceker
            return jsonify(dict(_ledger, conflict=True)), 409
        consumed = set(str(x) for x in (body.get("consumed") or []))
        _ledger["ledger"] = data
        _ledger["version"] += 1
        _ledger["buys"] = [b for b in _ledger["buys"] if str(b.get("id")) not in consumed]
        _ledger_save()
        return jsonify({"version": _ledger["version"]})


@app.route('/ledger/buy', methods=['POST'])
def ledger_buy():
    if not _check_api_secret():
        return jsonify({"error": "unauthorized"}), 401
    b = request.get_json(force=True, silent=True) or {}
    try:
        item = {"id": str(b["id"])[:64], "key": str(b["key"]), "qty": float(b["qty"]),
                "cost": float(b["cost"]), "t": float(b.get("t") or time.time() * 1000)}
        ok = item["qty"] > 0 and item["cost"] > 0 and len(item["key"].split(":")) == 2 \
            and all(x.isdigit() for x in item["key"].split(":"))
    except (KeyError, TypeError, ValueError):
        ok = False
    if not ok:
        return jsonify({"error": "gecersiz alis"}), 400
    with _ledger_lock:
        if not any(x.get("id") == item["id"] for x in _ledger["buys"]):
            _ledger["buys"].append(item)
            del _ledger["buys"][:-LEDGER_MAX_BUYS]
            _ledger_save()
    return jsonify({"ok": True})


# ============ URUN TAKIP AYARLARI (Tampermonkey "Takip" paneli ile calisma zamaninda degistirilebilir) ============
# bot_loop() her urun icin varsayilanlari (ITEM_WATCH_URLS / env) buraya yazar. Panel /watch-config ile urun bazinda
# aralik, dusus %, min adet, mutlak fiyat, yavas dusus % ve acik/kapali degistirir; degisiklik bir sonraki kontrolde gecerli olur.
# Yalnizca VARSAYILANDAN FARKLI degerler dosyaya yazilir (+ Gist yedegi); yeni urun eklenirse varsayilanla gelir.
WATCH_CFG_FILE = os.environ.get("WATCH_CFG_FILE", "/tmp/watch_cfg.json")
WATCH_FIELDS = {                 # alan -> (alt, ust)   (0 = kapali olan alanlarda 0 gecerli)
    "interval": (60, 3600), "drop_pct": (0.0, 90.0), "min_qty": (0, 10_000_000),     # drop_pct 0 = "dusus %" alarmi kapali
    "max_price": (0, 1e9), "slow_pct": (0, 90.0), "energy": (0, 1e6),
}
_item_cfg = {}                   # label -> gecerli ayarlar
_item_default = {}               # label -> varsayilan ayarlar
_item_status = {}                # label -> son durum (fiyat, kontrol zamani, son alarm ...)
_item_cfg_lock = threading.Lock()
_item_hb = [0.0]                 # urun zamanlayicisinin son calisma zamani (panelde "calisiyor mu")
JOB_FIELDS = {                   # is ilani ayarlari: alan -> (alt, ust)
    "interval": (60, 86400), "min_overtime": (0, 1000), "min_net": (0, 1e9), "rise_pct": (0, 1000),
}
_job_cfg = {}                    # is ilani: gecerli ayarlar
_job_default = {}                # is ilani: varsayilanlar
_job_status = {}                 # is ilani: son durum
_item_code_default = {}          # label -> KOD/env varsayilani (fabrika); kullanici varsayilani bunun ustune biner
_job_code_default = {}
_item_step_ref = [None]          # (test icin) tek bir zamanlama turunu calistiran fonksiyon


def _watch_clean(patch):
    """Tek bir urunun degisiklik sozlugunu dogrular. -> (temiz_sozluk, hata_listesi)"""
    clean, errs = {}, []
    if not isinstance(patch, dict):
        return clean, ["gecersiz govde"]
    for k, v in patch.items():
        if k == "enabled":
            if isinstance(v, bool):
                clean[k] = v
            elif v in (0, 1, "0", "1", "true", "false"):
                clean[k] = v in (1, "1", "true")
            else:
                errs.append("enabled: acik/kapali olmali")
        elif k in WATCH_FIELDS:
            if isinstance(v, bool):
                errs.append(f"{k}: sayi olmali")
                continue
            try:
                x = float(v)
            except (TypeError, ValueError):
                errs.append(f"{k}: sayi olmali")
                continue
            lo, hi = WATCH_FIELDS[k]
            if not (x == x) or x < lo or x > hi:
                errs.append(f"{k}: {lo:g} ile {hi:g} arasinda olmali")
                continue
            if k == "slow_pct" and 0 < x < 0.5:
                errs.append("slow_pct: 0 (kapali) ya da en az 0.5 olmali")
                continue
            if k == "drop_pct" and 0 < x < 0.1:
                errs.append("drop_pct: 0 (kapali) ya da en az 0.1 olmali")
                continue
            clean[k] = int(round(x)) if k == "interval" else x
        elif k != "url":
            errs.append(f"{k}: bilinmeyen alan")
    return clean, errs


def _job_clean(patch):
    """Is ilani ayar degisikliklerini dogrular. -> (temiz_sozluk, hata_listesi)"""
    clean, errs = {}, []
    if not isinstance(patch, dict):
        return clean, ["gecersiz govde"]
    for k, v in patch.items():
        if k == "enabled":
            if isinstance(v, bool):
                clean[k] = v
            elif v in (0, 1, "0", "1", "true", "false"):
                clean[k] = v in (1, "1", "true")
            else:
                errs.append("enabled: acik/kapali olmali")
        elif k in JOB_FIELDS:
            if isinstance(v, bool):
                errs.append(f"{k}: sayi olmali")
                continue
            try:
                x = float(v)
            except (TypeError, ValueError):
                errs.append(f"{k}: sayi olmali")
                continue
            lo, hi = JOB_FIELDS[k]
            if not (x == x) or x < lo or x > hi:
                errs.append(f"{k}: {lo:g} ile {hi:g} arasinda olmali")
                continue
            if k == "rise_pct" and 0 < x < 0.1:
                errs.append("rise_pct: 0 (her degisim) ya da en az 0.1 olmali")
                continue
            clean[k] = int(round(x)) if k == "interval" else x
        else:
            errs.append(f"{k}: bilinmeyen alan")
    return clean, errs


def _job_overrides():
    return {k: v for k, v in _job_cfg.items() if v != _job_default.get(k)}


def _watch_overrides():
    out = {}
    for lb, cfg in _item_cfg.items():
        d = _item_default.get(lb, {})
        diff = {k: v for k, v in cfg.items() if k != "url" and v != d.get(k)}
        if diff:
            out[lb] = diff
    return out


def _watch_defaults_diff():
    out = {}
    for lb, d in _item_default.items():
        c = _item_code_default.get(lb, {})
        diff = {k: v for k, v in d.items() if k != "url" and v != c.get(k)}
        if diff:
            out[lb] = diff
    return out


def _job_defaults_diff():
    return {k: v for k, v in _job_default.items() if v != _job_code_default.get(k)}


def _watch_cfg_save():
    try:
        with _item_cfg_lock:
            data = {"v": 2, "ts": time.time(), "defaults": _watch_defaults_diff(), "jobs_defaults": _job_defaults_diff(),
                    "overrides": _watch_overrides(), "jobs": _job_overrides()}
        tmp = WATCH_CFG_FILE + ".tmp"
        with open(tmp, "w") as f:
            _json.dump(data, f)
        os.replace(tmp, WATCH_CFG_FILE)
        _cloud_backup_async(force=True)          # ayar degisikligi nadirdir: bekletmeden Gist'e yedekle
    except Exception as e:
        print(f"[TAKIP] ayar kayit hatasi: {e}")


def _watch_cfg_load():
    try:
        _cloud_restore(WATCH_CFG_FILE, CLOUD_NAMES["WATCH"])
        with open(WATCH_CFG_FILE) as f:
            data = _json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        print(f"[TAKIP] ayar yukleme hatasi: {e}")
        return
    migrate = int(data.get("v", 1)) < 2        # eski (v1) dosya: kayitli degisiklikler ilk acilista VARSAYILAN olur
    n = nd = 0
    with _item_cfg_lock:
        for lb, patch in (data.get("defaults") or {}).items():             # 1) kullanici varsayilanlari
            if lb in _item_default:
                clean, _ = _watch_clean(patch)
                if clean:
                    _item_default[lb].update(clean)
                    _item_cfg[lb].update(clean)
                    nd += 1
        jd, _ = _job_clean(data.get("jobs_defaults") or {})
        if jd:
            _job_default.update(jd)
            _job_cfg.update(jd)
        for lb, patch in (data.get("overrides") or {}).items():            # 2) varsayilanin ustundeki degisiklikler
            if lb in _item_cfg:
                clean, _ = _watch_clean(patch)
                if clean:
                    _item_cfg[lb].update(clean)
                    n += 1
        jclean, _ = _job_clean(data.get("jobs") or {})
        if jclean:
            _job_cfg.update(jclean)
        if migrate:                                                         # mevcut ayarlar artik varsayilan
            for lb in _item_cfg:
                _item_default[lb] = dict(_item_cfg[lb])
            _job_default.clear()
            _job_default.update(_job_cfg)
    print(f"[TAKIP] kayitli ayar yuklendi: {nd} urun varsayilani, {n} urun degisikligi" + (f"; is ilani: {sorted(jclean)}" if jclean else "")
          + ("; ESKI KAYIT -> mevcut ayarlar varsayilan yapildi" if migrate else "") + ".")
    if migrate:
        _watch_cfg_save()


def _watch_state():
    with _item_cfg_lock:
        items = []
        for lb, cfg in _item_cfg.items():
            d = _item_default.get(lb, {})
            items.append(dict(cfg, label=lb, default={k: d.get(k) for k in list(WATCH_FIELDS) + ["enabled"]},
                              modified=any(cfg.get(k) != d.get(k) for k in cfg if k != "url"),
                              status=dict(_item_status.get(lb) or {})))
        job = dict(_job_cfg, default=dict(_job_default), modified=_job_cfg != _job_default, status=dict(_job_status))
        return {"ok": True, "now": time.time(), "heartbeat": _item_hb[0], "items": items, "job": job,
                "limits": {k: list(v) for k, v in WATCH_FIELDS.items()},
                "job_limits": {k: list(v) for k, v in JOB_FIELDS.items()}, "site_refresh_sec": 120,
                "user_defaults": bool(_watch_defaults_diff() or _job_defaults_diff())}


@app.route('/watch-config', methods=['GET', 'POST'])
def watch_config():
    if not _check_api_secret():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if request.method == 'POST':
        body = request.get_json(force=True, silent=True) or {}
        errors, plan = {}, {}
        with _item_cfg_lock:
            labels = list(_item_cfg)
            if isinstance(body.get("all"), dict):                      # tum liste icin toplu uygulama
                clean, errs = _watch_clean(body["all"])
                if errs:
                    errors["all"] = errs
                for lb in labels:
                    plan.setdefault(lb, {}).update(clean)
            for lb, patch in (body.get("items") or {}).items():
                if lb not in _item_cfg:
                    errors[lb] = ["bilinmeyen urun"]
                    continue
                clean, errs = _watch_clean(patch)
                if errs:
                    errors[lb] = errs
                plan.setdefault(lb, {}).update(clean)
            reset = labels if body.get("reset_all") else [lb for lb in (body.get("reset") or []) if lb in _item_cfg]
            jplan = {}
            if "jobs" in body:                                          # is ilani ayarlari
                jplan, jerrs = _job_clean(body["jobs"])
                if jerrs:
                    errors["jobs"] = jerrs
            if errors:                                                  # ATOMIK: hata varsa hicbir sey degismez
                return jsonify({"ok": False, "errors": errors}), 400
            if body.get("reset_jobs") or body.get("reset_all"):
                _job_cfg.clear()
                _job_cfg.update(_job_default)
            _job_cfg.update(jplan)
            for lb in reset:
                _item_cfg[lb] = dict(_item_default[lb])
            for lb, patch in plan.items():
                if lb not in reset or patch:
                    _item_cfg[lb].update(patch)
            if body.get("factory_reset"):                               # kod/env varsayilanlarina don (kullanici varsayilanlari silinir)
                for lb in _item_cfg:
                    _item_default[lb] = dict(_item_code_default[lb])
                    _item_cfg[lb] = dict(_item_default[lb])
                _job_default.clear()
                _job_default.update(_job_code_default)
                _job_cfg.clear()
                _job_cfg.update(_job_default)
            elif body.get("make_default"):                              # mevcut ayarlar YENI varsayilan olur
                for lb in _item_cfg:
                    _item_default[lb] = dict(_item_cfg[lb])
                _job_default.clear()
                _job_default.update(_job_cfg)
        _watch_cfg_save()
    return jsonify(_watch_state())


# Thread'i modul seviyesinde baslatiyoruz - Render'da "gunicorn app:app" gibi
# bir start command kullanilsa bile bot thread'i mutlaka baslasin diye.
_bot_thread = threading.Thread(target=bot_loop, daemon=True)
_bot_thread.start()
_license_telegram_thread = threading.Thread(target=_telegram_license_loop, daemon=True)
_license_telegram_thread.start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
