# -*- coding: utf-8 -*-
"""
Игровой сервер + Telegram-бот (всё в одном файле).
Запуск: BOT_TOKEN=xxx python server.py
Для gunicorn используй ТОЛЬКО 1 воркер: gunicorn -w 1 --threads 8 server:app
"""
import os, io, json, time, hmac, hashlib, threading, re, html
from urllib.parse import parse_qsl
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

# ======================= НАСТРОЙКИ =======================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9073347951:AAHr5-Ul6WBgqXhoonJWcVD4Lt64rMDZ6VE")
# Админы: ты и друг (можно переопределить через env ADMIN_IDS="1,2")
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "7872184166,6795794125").split(",") if x.strip()]
ADMIN_ID = ADMIN_IDS[0]
# Канал для бэкапов
BACKUP_CHANNEL_ID = int(os.environ.get("BACKUP_CHANNEL_ID", "-1005626033006"))
ANTI_CHEAT_MAX_CASH_DELTA = int(os.environ.get("ANTI_CHEAT_MAX_CASH_DELTA", "500000"))
# Если 1 — API принимает только запросы с валидным Telegram initData
REQUIRE_INIT_DATA = os.environ.get("REQUIRE_INIT_DATA", "0") == "1"
DB_FILE = "players_db.json"
SUMMARY_FILE = "players_summary.txt"
ANALYTICS_FILE = "game_analytics.txt"
BACKUP_INTERVAL = 600      # сек, автобэкап в канал (если были изменения)
ONLINE_WINDOW = 120        # сек, сколько считаем игрока «онлайн»
START_MONEY = 5000

app = Flask(__name__)
CORS(app)

LOCK = threading.RLock()   # потокобезопасность БД
DB = {"players": {}, "meta": {"max_online": 0, "created": int(time.time())}}
DIRTY = False
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


# ======================= TELEGRAM =======================
def tg(method, data=None, files=None, timeout=20):
    """Безопасный вызов Telegram API: никогда не бросает исключений."""
    try:
        r = requests.post(f"{TG_API}/{method}", data=data, files=files, timeout=timeout)
        return r.json()
    except Exception as e:
        print(f"[TG] {method} ошибка: {e}")
        return None


def send(chat_id, text):
    return tg("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                              "disable_web_page_preview": "true"})


def alert_admins(text):
    for a in ADMIN_IDS:
        send(a, text)


def esc(s):
    return html.escape(str(s))


# ======================= БАЗА ДАННЫХ =======================
def new_player(tg_id, nickname=None):
    now = int(time.time())
    return {
        "tg_id": tg_id, "nickname": nickname or f"Player{tg_id % 100000}",
        "level": 1, "xp": 0, "cash": START_MONEY, "bank": 0,
        "save_version": 0, "admin_rev": 0, "wanted": 0, "health": 100,
        "position": {}, "garage": [], "weapons": [], "properties": [], "missions": {},
        "stats": {"kills": 0, "deaths": 0, "cars_stolen": 0, "distance": 0,
                  "earned": 0, "spent": 0, "playtime": 0},
        "ip": "", "device": "", "created": now, "last_seen": now,
        "banned": False, "ban_reason": "",
    }


def save_db():
    global DIRTY
    with LOCK:
        tmp = DB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(DB, f, ensure_ascii=False)
        os.replace(tmp, DB_FILE)
        DIRTY = False


def mark_dirty():
    global DIRTY
    DIRTY = True


def load_db():
    """Загрузка: локальный файл, иначе — из закреплённого сообщения канала."""
    global DB
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, encoding="utf-8") as f:
                DB = json.load(f)
            print(f"[DB] загружено игроков: {len(DB['players'])}")
            return
        except Exception as e:
            print("[DB] битый локальный файл:", e)
    try:
        chat = tg("getChat", {"chat_id": BACKUP_CHANNEL_ID})
        doc = (chat or {}).get("result", {}).get("pinned_message", {}).get("document")
        if doc and doc.get("file_name") == DB_FILE:
            info = tg("getFile", {"file_id": doc["file_id"]})
            path = info["result"]["file_path"]
            raw = requests.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}", timeout=30)
            DB = raw.json()
            save_db()
            print(f"[DB] восстановлено из канала: {len(DB['players'])} игроков")
    except Exception as e:
        print("[DB] не удалось восстановить из канала:", e)


def find_player(q):
    """Поиск по tg_id или нику (без учёта регистра). Вызывать под LOCK."""
    q = str(q).strip().lstrip("@")
    if q.isdigit() and q in DB["players"]:
        return DB["players"][q]
    for p in DB["players"].values():
        if p["nickname"].lower() == q.lower():
            return p
    return None


def online_count():
    now = time.time()
    return sum(1 for p in DB["players"].values() if now - p["last_seen"] < ONLINE_WINDOW)


def touch_online():
    n = online_count()
    if n > DB["meta"].get("max_online", 0):
        DB["meta"]["max_online"] = n


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600}ч {sec % 3600 // 60}м"


def money(n):
    return f"${int(n):,}"


# ======================= БЭКАП =======================
def build_reports():
    with LOCK:
        ps = list(DB["players"].values())
        day = time.time() - 86400
        lines = [f"Всего игроков: {len(ps)}", ""]
        for p in sorted(ps, key=lambda x: -(x["cash"] + x["bank"])):
            lines.append(f"{p['tg_id']} | {p['nickname']} | lvl {p['level']} | "
                         f"cash {p['cash']} | bank {p['bank']} | ip {p['ip']} | "
                         f"{p['device']} | {'BAN' if p['banned'] else 'ok'}")
        with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        total = sum(p["cash"] + p["bank"] for p in ps)
        an = [f"Время отчёта: {time.strftime('%Y-%m-%d %H:%M:%S')}",
              f"Игроков всего: {len(ps)}",
              f"Активных за 24ч: {sum(1 for p in ps if p['last_seen'] > day)}",
              f"Онлайн сейчас: {online_count()}  (макс: {DB['meta'].get('max_online', 0)})",
              f"Общий баланс в игре: {money(total)}",
              f"Всего убийств: {sum(p['stats']['kills'] for p in ps)}",
              f"Всего угнано авто: {sum(p['stats']['cars_stolen'] for p in ps)}"]
        with open(ANALYTICS_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(an))
        save_db()


def do_backup(pin=True):
    """Выгружает 3 файла в канал; БД отправляется последней и закрепляется."""
    build_reports()
    ok = False
    for fn in (SUMMARY_FILE, ANALYTICS_FILE, DB_FILE):
        try:
            with open(fn, "rb") as f:
                res = tg("sendDocument", {"chat_id": BACKUP_CHANNEL_ID, "caption": f"📦 {fn} • {time.strftime('%d.%m %H:%M')}"},
                         files={"document": (fn, f)}, timeout=60)
            if fn == DB_FILE and res and res.get("ok"):
                ok = True
                if pin:
                    tg("pinChatMessage", {"chat_id": BACKUP_CHANNEL_ID,
                                          "message_id": res["result"]["message_id"],
                                          "disable_notification": "true"})
        except Exception as e:
            print("[BACKUP] ошибка:", e)
    return ok


def backup_loop():
    while True:
        time.sleep(BACKUP_INTERVAL)
        try:
            if DIRTY:
                do_backup()
        except Exception as e:
            print("[BACKUP LOOP]", e)


# ======================= АВТОРИЗАЦИЯ API =======================
def verify_init_data(init_data):
    """Проверка подписи Telegram WebApp initData. Возвращает tg_id или None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got = pairs.pop("hash", "")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(calc, got):
            return int(json.loads(pairs["user"])["id"])
    except Exception:
        pass
    return None


def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "") or "").split(",")[0].strip()


def get_player(data):
    """Возвращает (player, error_response). Вызывать под LOCK."""
    tg_id = None
    if data.get("init_data"):
        tg_id = verify_init_data(data["init_data"])
        if tg_id is None:
            return None, (jsonify(ok=False, error="bad_init_data"), 403)
    elif REQUIRE_INIT_DATA:
        return None, (jsonify(ok=False, error="init_data_required"), 403)
    else:
        try:
            tg_id = int(data.get("tg_id"))
        except Exception:
            return None, (jsonify(ok=False, error="tg_id_required"), 400)
    p = DB["players"].get(str(tg_id))
    if not p:
        return None, (jsonify(ok=False, error="player_not_found"), 404)
    if p["banned"]:
        return None, (jsonify(ok=False, error="banned", reason=p["ban_reason"]), 403)
    p["last_seen"] = int(time.time())
    p["ip"] = client_ip() or p["ip"]
    if data.get("device"):
        p["device"] = str(data["device"])[:60]
    touch_online()
    return p, None


def public_profile(p):
    return {k: p[k] for k in ("tg_id", "nickname", "level", "xp", "cash", "bank", "save_version", "admin_rev",
                              "wanted", "health", "position", "garage", "weapons", "properties",
                              "missions", "stats")}


def body():
    return request.get_json(silent=True) or {}


# ======================= API =======================
@app.route("/api/health")
def health():
    return jsonify(ok=True, players=len(DB["players"]), online=online_count())


@app.route("/api/player/auth", methods=["POST"])
def api_auth():
    """Вход/регистрация игрока. Вызывается игрой при запуске."""
    d = body()
    tg_id = verify_init_data(d["init_data"]) if d.get("init_data") else None
    if tg_id is None:
        if REQUIRE_INIT_DATA:
            return jsonify(ok=False, error="bad_init_data"), 403
        try:
            tg_id = int(d.get("tg_id"))
        except Exception:
            return jsonify(ok=False, error="tg_id_required"), 400
    with LOCK:
        p = DB["players"].get(str(tg_id))
        if not p:
            p = new_player(tg_id, (d.get("nickname") or "")[:20] or None)
            DB["players"][str(tg_id)] = p
        if p["banned"]:
            return jsonify(ok=False, error="banned", reason=p["ban_reason"]), 403
        p["last_seen"] = int(time.time())
        p["ip"] = client_ip()
        p["device"] = str(d.get("device", p["device"]))[:60]
        touch_online()
        mark_dirty()
        return jsonify(ok=True, player=public_profile(p))


@app.route("/api/player/save", methods=["POST"])
def api_save():
    d = body()
    with LOCK:
        p, err = get_player(d)
        if err:
            return err
        # 1. версия сохранения
        ver = d.get("save_version")
        if not isinstance(ver, int) or ver <= p["save_version"]:
            return jsonify(ok=False, error="old_save_version", server_version=p["save_version"]), 409
        # 2. админ менял баланс — клиент должен сначала синхронизироваться
        if d.get("admin_rev", 0) != p["admin_rev"]:
            return jsonify(ok=False, error="admin_sync", player=public_profile(p)), 409
        acc = d.get("account") or {}
        wanted = acc.get("wanted", d.get("wanted", p["wanted"]))
        health = acc.get("health", d.get("health", p["health"]))
        if not isinstance(wanted, int) or not 0 <= wanted <= 6:
            return jsonify(ok=False, error="bad_wanted"), 400
        if not isinstance(health, (int, float)) or not 0 <= health <= 100:
            return jsonify(ok=False, error="bad_health"), 400
        try:
            cash = int(acc.get("cash", p["cash"])); bank = int(acc.get("bank", p["bank"]))
            level = int(acc.get("level", p["level"])); xp = int(acc.get("xp", p["xp"]))
        except Exception:
            return jsonify(ok=False, error="bad_account"), 400
        if min(cash, bank, level, xp) < 0:
            return jsonify(ok=False, error="negative_values"), 400
        # 3. античит: прирост денег
        delta = (cash + bank) - (p["cash"] + p["bank"])
        if delta > ANTI_CHEAT_MAX_CASH_DELTA:
            alert_admins(f"🚨 <b>Подозрение на накрутку</b>\nИгрок: {esc(p['nickname'])} (<code>{p['tg_id']}</code>)\n"
                         f"Прирост: {money(delta)} (лимит {money(ANTI_CHEAT_MAX_CASH_DELTA)})\nIP: {esc(p['ip'])}")
            return jsonify(ok=False, error="anticheat_cash_delta"), 400
        # 4. применяем
        p.update(cash=cash, bank=bank, level=level, xp=xp, wanted=wanted, health=health, save_version=ver)
        for key in ("position", "garage", "weapons", "properties", "missions"):
            if key in d:
                p[key] = d[key]
        for k, v in (d.get("stats_delta") or {}).items():
            if k in p["stats"] and isinstance(v, (int, float)) and v > 0:
                p["stats"][k] += v
        mark_dirty()
        return jsonify(ok=True, save_version=p["save_version"])


@app.route("/api/player/bank", methods=["POST"])
def api_bank():
    d = body()
    with LOCK:
        p, err = get_player(d)
        if err:
            return err
        action = d.get("action")
        try:
            amount = int(d.get("amount"))
        except Exception:
            return jsonify(ok=False, error="bad_amount"), 400
        if amount <= 0:
            return jsonify(ok=False, error="amount_must_be_positive"), 400
        if action == "deposit":
            if p["cash"] < amount:
                return jsonify(ok=False, error="not_enough_cash"), 400
            p["cash"] -= amount; p["bank"] += amount
        elif action == "withdraw":
            if p["bank"] < amount:
                return jsonify(ok=False, error="not_enough_bank"), 400
            p["bank"] -= amount; p["cash"] += amount
        elif action == "transfer":
            tgt = find_player(d.get("target_tg_id") or d.get("target_nickname") or "")
            if not tgt:
                return jsonify(ok=False, error="target_not_found"), 404
            if tgt["tg_id"] == p["tg_id"]:
                return jsonify(ok=False, error="self_transfer"), 400
            if tgt["banned"]:
                return jsonify(ok=False, error="target_banned"), 400
            if p["bank"] < amount:
                return jsonify(ok=False, error="not_enough_bank"), 400
            p["bank"] -= amount; tgt["bank"] += amount
            threading.Thread(target=send, args=(
                tgt["tg_id"], f"💸 Игрок {esc(p['nickname'])} перевёл вам {money(amount)} на счёт!"), daemon=True).start()
        else:
            return jsonify(ok=False, error="bad_action"), 400
        mark_dirty()
        return jsonify(ok=True, cash=p["cash"], bank=p["bank"])


@app.route("/api/player/nickname", methods=["POST"])
def api_nick():
    d = body()
    with LOCK:
        p, err = get_player(d)
        if err:
            return err
        nick = str(d.get("nickname", "")).strip()
        if not 3 <= len(nick) <= 20:
            return jsonify(ok=False, error="nick_length_3_20"), 400
        if not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_\-. ]+", nick):
            return jsonify(ok=False, error="nick_bad_chars"), 400
        for o in DB["players"].values():
            if o["tg_id"] != p["tg_id"] and o["nickname"].lower() == nick.lower():
                return jsonify(ok=False, error="nick_taken"), 409
        p["nickname"] = nick
        mark_dirty()
        return jsonify(ok=True, nickname=nick)


@app.route("/api/player/profile")
def api_profile():
    with LOCK:
        p, err = get_player({"tg_id": request.args.get("tg_id"), "init_data": request.args.get("init_data")})
        if err:
            return err
        return jsonify(ok=True, player=public_profile(p))


@app.route("/api/leaderboard")
def api_top():
    by = request.args.get("by", "money")
    limit = min(max(int(request.args.get("limit", 10) or 10), 1), 50)
    keys = {"money": lambda p: p["cash"] + p["bank"], "level": lambda p: (p["level"], p["xp"]),
            "kills": lambda p: p["stats"]["kills"], "playtime": lambda p: p["stats"]["playtime"]}
    if by not in keys:
        return jsonify(ok=False, error="bad_by"), 400
    with LOCK:
        ps = sorted((p for p in DB["players"].values() if not p["banned"]), key=keys[by], reverse=True)[:limit]
        return jsonify(ok=True, by=by, top=[{"rank": i + 1, "nickname": p["nickname"], "level": p["level"],
                                             "xp": p["xp"], "money": p["cash"] + p["bank"],
                                             "kills": p["stats"]["kills"], "playtime": p["stats"]["playtime"]}
                                            for i, p in enumerate(ps)])


# ======================= КОМАНДЫ БОТА =======================
def card(p):
    done = sum(1 for v in p["missions"].values() if v) if isinstance(p["missions"], dict) else len(p["missions"])
    return (f"👤 <b>{esc(p['nickname'])}</b>\n🎖 Уровень: {p['level']} (XP {p['xp']})\n"
            f"💵 Наличные: {money(p['cash'])}\n🏦 Банк: {money(p['bank'])}\n"
            f"🚗 Машин в гараже: {len(p['garage'])}\n📋 Миссий пройдено: {done}\n"
            f"⏱ Время в игре: {fmt_time(p['stats']['playtime'])}")


def profile_text(p):
    s = p["stats"]
    kd = round(s["kills"] / s["deaths"], 2) if s["deaths"] else s["kills"]
    return (card(p) + f"\n\n📊 <b>Статистика</b>\n⚔️ K/D: {kd} ({s['kills']}/{s['deaths']})\n"
            f"🚘 Угнано авто: {s['cars_stolen']}\n🛣 Пробег: {round(s['distance'] / 1000, 1)} км\n"
            f"🏠 Недвижимость: {len(p['properties'])}\n💰 Заработано: {money(s['earned'])}\n"
            f"💸 Потрачено: {money(s['spent'])}")


def on_message(msg):
    try:
        uid = msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        if not text.startswith("/") or msg["chat"]["type"] != "private":
            return
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        is_admin = uid in ADMIN_IDS
        with LOCK:
            me = DB["players"].get(str(uid))

            # ---- игроки ----
            if cmd == "/start":
                if me and me["banned"]:
                    return send(uid, "⛔ Вы забанены.")
                return send(uid, card(me) if me else "Привет! 🎮 Сначала зайди в игру — профиль создастся автоматически.")
            if cmd == "/profile":
                return send(uid, profile_text(me) if me else "Профиль не найден. Зайди в игру.")
            if cmd == "/top":
                ps = sorted((p for p in DB["players"].values() if not p["banned"]),
                            key=lambda p: -(p["cash"] + p["bank"]))[:5]
                t = "🏆 <b>Топ-5 богатейших</b>\n" + "\n".join(
                    f"{i + 1}. {esc(p['nickname'])} — {money(p['cash'] + p['bank'])}" for i, p in enumerate(ps))
                return send(uid, t if ps else "Пока нет игроков.")

            # ---- админ ----
            if not is_admin:
                return
            if cmd == "/stats":
                ps = list(DB["players"].values()); day = time.time() - 86400
                t = (f"📊 <b>Сервер</b>\nОнлайн: {online_count()} (макс {DB['meta'].get('max_online', 0)})\n"
                     f"Всего игроков: {len(ps)}\nАктивных за 24ч: {sum(1 for p in ps if p['last_seen'] > day)}\n"
                     f"Общий баланс: {money(sum(p['cash'] + p['bank'] for p in ps))}\n\n")
                for p in sorted(ps, key=lambda x: -(x["cash"] + x["bank"]))[:40]:
                    t += (f"• <code>{p['tg_id']}</code> {esc(p['nickname'])} | lvl {p['level']} | "
                          f"{money(p['cash'] + p['bank'])} | {esc(p['ip'])} | {esc(p['device'])}\n")
                for i in range(0, len(t), 3900):
                    send(uid, t[i:i + 3900])
                return
            if cmd == "/player":
                p = find_player(" ".join(args)) if args else None
                return send(uid, (profile_text(p) + f"\n\n🆔 <code>{p['tg_id']}</code>\n🌐 {esc(p['ip'])}\n"
                                  f"📱 {esc(p['device'])}\n🚫 Бан: {p['banned']} {esc(p['ban_reason'])}")
                            if p else "Использование: /player <tg_id или ник> (не найден)")
            if cmd == "/give":
                if len(args) != 3 or args[1] not in ("cash", "bank", "level", "xp"):
                    return send(uid, "Использование: /give <tg_id> <cash|bank|level|xp> <amount>")
                p = find_player(args[0])
                try:
                    amt = int(args[2])
                except ValueError:
                    return send(uid, "❌ amount должно быть числом")
                if not p:
                    return send(uid, "❌ Игрок не найден")
                p[args[1]] = max(0, p[args[1]] + amt)
                p["admin_rev"] += 1   # игра обязана синхронизироваться, иначе save перезатрёт
                mark_dirty()
                send(p["tg_id"], f"🎁 Администратор изменил ваш баланс: {args[1]} {'+' if amt >= 0 else ''}{amt}")
                return send(uid, f"✅ {esc(p['nickname'])}: {args[1]} теперь {p[args[1]]}")
            if cmd in ("/ban", "/unban"):
                if not args:
                    return send(uid, f"Использование: {cmd} <tg_id>" + (" [причина]" if cmd == "/ban" else ""))
                p = find_player(args[0])
                if not p:
                    return send(uid, "❌ Игрок не найден")
                p["banned"] = cmd == "/ban"
                p["ban_reason"] = " ".join(args[1:]) if cmd == "/ban" else ""
                mark_dirty()
                send(p["tg_id"], "⛔ Вы забанены. " + esc(p["ban_reason"]) if p["banned"] else "✅ Вы разбанены.")
                return send(uid, f"✅ {esc(p['nickname'])}: {'забанен' if p['banned'] else 'разбанен'}")
        if cmd == "/backup":
            send(uid, "⏳ Делаю бэкап...")
            return send(uid, "✅ Бэкап в канале" if do_backup() else "❌ Не удалось отправить бэкап")
    except Exception as e:
        print("[on_message] ошибка:", e)


def poll_loop():
    """Long polling. 409 Conflict (два инстанса при деплое) — ждём и пробуем снова."""
    tg("deleteWebhook")
    offset = 0
    while True:
        try:
            r = requests.get(f"{TG_API}/getUpdates", params={"offset": offset, "timeout": 25,
                             "allowed_updates": json.dumps(["message"])}, timeout=35)
            data = r.json()
            if r.status_code == 409 or data.get("error_code") == 409:
                print("[POLL] 409 Conflict, жду 10с")
                time.sleep(10); continue
            for u in data.get("result", []):
                offset = u["update_id"] + 1
                if "message" in u:
                    threading.Thread(target=on_message, args=(u["message"],), daemon=True).start()
        except Exception as e:
            print("[POLL] ошибка:", e)
            time.sleep(5)


_started = False
def start_background():
    global _started
    if _started:
        return
    _started = True
    load_db()
    if BOT_TOKEN:
        threading.Thread(target=poll_loop, daemon=True).start()
        threading.Thread(target=backup_loop, daemon=True).start()
    else:
        print("⚠️ BOT_TOKEN не задан — бот и бэкапы отключены")


start_background()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), threaded=True)
