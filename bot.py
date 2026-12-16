import os
import io
import json
import time
import uuid
import hmac
import hashlib
import random
import datetime
import tempfile
import subprocess
import threading
import qrcode
import razorpay
import telebot
import imageio_ffmpeg
from telebot import types
from flask import Flask, request, jsonify, redirect

# ==========================================
# 1. CONFIGURATION & PERMANENT ENV VARIABLES
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("ADMIN_ID", "0").strip() or 0)
BOT_USERNAME = os.environ.get("BOT_USERNAME", "Haygoodvideo_bot").strip().replace("@", "")

# Permanent Channel IDs (Render Environment me save karne par deploy ke baad bhi nahi hatega)
ENV_STOCK_CHANNEL_ID = os.environ.get("STOCK_CHANNEL_ID", "").strip()
ENV_VIP_CHANNEL_ID = os.environ.get("VIP_CHANNEL_ID", "").strip()

RENDER_URL = os.environ.get("RENDER_URL", "https://my-video-bot-ql0o.onrender.com").strip().rstrip("/")
if not RENDER_URL.startswith("http"):
    RENDER_URL = "https://my-video-bot-ql0o.onrender.com"

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()

DEFAULT_USDT_WALLET = "TQ9YtUBoGtppAgnanF4o3YSM8WiCzzkeF9"
FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)

rzp_client = None
if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET:
    rzp_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

DATA_FILE = "bot_data.json"
data_lock = threading.Lock()
user_last_action = {}

# ==========================================
# 2. DATABASE HELPERS (bot_data.json)
# ==========================================
DEFAULT_DATA = {
    "users": {},
    "sub_admins": [],
    "banned_users": [],
    "plans": {
        "silver": {
            "name": "💎 Silver Pack (30 Days)",
            "price": 399,
            "usd_price": 15,
            "days": 30,
            "channel_id": ENV_VIP_CHANNEL_ID,
            "custom_link": ""
        },
        "gold": {
            "name": "💎 Gold Pack (60 Days)",
            "price": 599,
            "usd_price": 25,
            "days": 60,
            "channel_id": ENV_VIP_CHANNEL_ID,
            "custom_link": ""
        },
        "diamond": {
            "name": "💎 Diamond VIP (180 Days)",
            "price": 999,
            "usd_price": 45,
            "days": 180,
            "channel_id": ENV_VIP_CHANNEL_ID,
            "custom_link": ""
        }
    },
    "user_locks": {},
    "invite_aliases": {},
    "demos": [],
    "source_pool": [],
    "used_demo_pool_ids": [],
    "vip_posted_pool_ids": [],
    "vip_known_signatures": [],
    "vip_known_file_unique_ids": [],
    "last_scanned_stock_mid": 0,
    "last_scanned_vip_mid": 0,
    "stock_channel_id": ENV_STOCK_CHANNEL_ID,
    "vip_channel_id": ENV_VIP_CHANNEL_ID,
    "auto_daily_demo": True,
    "auto_channel_sync": True,
    "auto_vip_instant_forward": True,
    "vip_daily_schedule_target": 50,
    "vip_scheduled_today_count": 0,
    "vip_schedule_date": "",
    "last_vip_drip_ts": 0,
    "last_rotation_ts": 0,
    "daily_demo_target": 12,
    "one_time_demo_lock": True,
    "usdt_address": DEFAULT_USDT_WALLET,
    "usdt_qr_file_id": "",
    "stats": {
        "razorpay_paid": 0,
        "binance_paid": 0,
        "vip_uploaded": 0,
        "duplicates_blocked": 0,
        "demos_trimmed": 0
    },
    "activity_logs": [],
    "admin_state": {}
}

def load_data():
    with data_lock:
        if not os.path.exists(DATA_FILE):
            fresh = json.loads(json.dumps(DEFAULT_DATA))
            with open(DATA_FILE, "w") as f:
                json.dump(fresh, f, indent=4)
            return fresh
        try:
            with open(DATA_FILE, "r") as f:
                data = json.load(f)
            for k, v in DEFAULT_DATA.items():
                if k not in data:
                    data[k] = v
            if not data.get("stock_channel_id") and ENV_STOCK_CHANNEL_ID:
                data["stock_channel_id"] = ENV_STOCK_CHANNEL_ID
            if not data.get("vip_channel_id") and ENV_VIP_CHANNEL_ID:
                data["vip_channel_id"] = ENV_VIP_CHANNEL_ID
                for pk in data["plans"]:
                    data["plans"][pk]["channel_id"] = ENV_VIP_CHANNEL_ID
            return data
        except Exception:
            return json.loads(json.dumps(DEFAULT_DATA))

def save_data(data):
    with data_lock:
        with open(DATA_FILE, "w") as f:
            json.dump(data, f, indent=4)

def add_log(data, text):
    logs = data.get("activity_logs", [])
    ts_str = time.strftime("%d-%b %H:%M", time.localtime())
    logs.append(f"[{ts_str}] {text}")
    data["activity_logs"] = logs[-35:]

def is_owner(uid):
    return int(uid) == OWNER_ID and OWNER_ID != 0

def is_admin(uid, data=None):
    uid_int = int(uid)
    if is_owner(uid_int):
        return True
    if data is None:
        data = load_data()
    return uid_int in [int(x) for x in data.get("sub_admins", [])]

def is_premium(uid_str, data):
    if is_admin(int(uid_str), data):
        return True
    u = data.get("users", {}).get(str(uid_str), {})
    return int(u.get("expiry", 0)) > int(time.time())

def is_spamming(uid):
    now = time.time()
    last = user_last_action.get(uid, 0)
    if now - last < 0.7:
        return True
    user_last_action[uid] = now
    return False

def get_ist_now():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)

def generate_qr_image(qr_text, filename="qr.png"):
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    bio.name = filename
    img.save(bio, "PNG")
    bio.seek(0)
    return bio

# ==========================================
# 3. SILENT BACKGROUND VIDEO FINGERPRINT & ANTI-DUPLICATE ENGINE
# (Never sends or shows any video to Admin)
# ==========================================
def build_video_signature(video_obj):
    f_uid = getattr(video_obj, "file_unique_id", "") or ""
    dur = int(getattr(video_obj, "duration", 0) or 0)
    w = int(getattr(video_obj, "width", 0) or 0)
    h = int(getattr(video_obj, "height", 0) or 0)
    fsize = int(getattr(video_obj, "file_size", 0) or 0)
    sig = f"v_{dur}_{w}x{h}_{fsize}"
    return f_uid, sig

def is_already_in_vip(data, item):
    f_uid = item.get("file_unique_id", "")
    sig = item.get("signature", "")
    known_uids = set(data.get("vip_known_file_unique_ids", []))
    known_sigs = set(data.get("vip_known_signatures", []))
    if f_uid and f_uid in known_uids:
        return True
    if sig and sig in known_sigs:
        return True
    return False

def register_item_in_vip(data, item):
    f_uid = item.get("file_unique_id", "")
    sig = item.get("signature", "")
    if f_uid:
        uids = set(data.get("vip_known_file_unique_ids", []))
        uids.add(f_uid)
        data["vip_known_file_unique_ids"] = list(uids)
    if sig:
        sigs = set(data.get("vip_known_signatures", []))
        sigs.add(sig)
        data["vip_known_signatures"] = list(sigs)

def silent_background_channel_sync(data, batch_limit=45):
    """
    Silently checks old/new videos in VIP and Stock channels in background.
    Does NOT send any video to Owner/Admin chat! Uses copy_message into Stock channel
    only as a hidden metadata probe and deletes it immediately.
    """
    if not data.get("auto_channel_sync", True):
        return 0, 0

    stock_id_str = str(data.get("stock_channel_id", "")).strip()
    vip_id_str = str(data.get("vip_channel_id", "")).strip()
    if not stock_id_str or not vip_id_str:
        return 0, 0

    stock_ch = int(stock_id_str)
    vip_ch = int(vip_id_str)

    vip_added = 0
    stock_added = 0

    # 1. Silently probe VIP Channel old videos so duplicates are never uploaded
    try:
        probe_v = bot.send_message(vip_ch, ".", disable_notification=True)
        latest_vip_mid = probe_v.message_id
        bot.delete_message(vip_ch, latest_vip_mid)

        last_v = int(data.get("last_scanned_vip_mid", 0))
        if last_v == 0:
            last_v = max(0, latest_vip_mid - 250)

        end_v = min(latest_vip_mid, last_v + batch_limit)
        for mid in range(last_v + 1, end_v):
            try:
                # Copy inside stock_ch silently and delete immediately — Admin never sees anything!
                copied = bot.copy_message(stock_ch, vip_ch, mid, disable_notification=True)
                # Inspect via forward to stock_ch? copy_message returns MessageId only, so use forward_message into stock_ch
                bot.delete_message(stock_ch, copied.message_id)
                fwd = bot.forward_message(stock_ch, vip_ch, mid, disable_notification=True)
                bot.delete_message(stock_ch, fwd.message_id)

                if fwd.content_type == "video" and fwd.video:
                    f_uid, sig = build_video_signature(fwd.video)
                    reg = {"file_unique_id": f_uid, "signature": sig}
                    if not is_already_in_vip(data, reg):
                        register_item_in_vip(data, reg)
                        vip_added += 1
                elif fwd.content_type == "photo" and fwd.photo:
                    ph = fwd.photo[-1]
                    f_uid = getattr(ph, "file_unique_id", "") or ""
                    sig = f"p_{getattr(ph, 'width', 0)}x{getattr(ph, 'height', 0)}_{getattr(ph, 'file_size', 0)}"
                    reg = {"file_unique_id": f_uid, "signature": sig}
                    if not is_already_in_vip(data, reg):
                        register_item_in_vip(data, reg)
                        vip_added += 1
            except Exception:
                pass
        data["last_scanned_vip_mid"] = end_v - 1 if end_v > last_v + 1 else latest_vip_mid - 1
    except Exception as e:
        print("Silent VIP sync skip:", e)

    # 2. Silently probe Stock Channel old videos and add them to source_pool
    try:
        probe_s = bot.send_message(stock_ch, ".", disable_notification=True)
        latest_stk_mid = probe_s.message_id
        bot.delete_message(stock_ch, latest_stk_mid)

        last_s = int(data.get("last_scanned_stock_mid", 0))
        if last_s == 0:
            last_s = max(0, latest_stk_mid - 250)

        end_s = min(latest_stk_mid, last_s + batch_limit)
        pool = data.get("source_pool", [])
        existing_uids = {p.get("file_unique_id") for p in pool if p.get("file_unique_id")}
        existing_sigs = {p.get("signature") for p in pool if p.get("signature")}

        for mid in range(last_s + 1, end_s):
            try:
                fwd = bot.forward_message(stock_ch, stock_ch, mid, disable_notification=True)
                bot.delete_message(stock_ch, fwd.message_id)

                if fwd.content_type == "video" and fwd.video:
                    f_uid, sig = build_video_signature(fwd.video)
                    if (f_uid and f_uid in existing_uids) or (sig and sig in existing_sigs):
                        continue
                    pool.append({
                        "id": str(uuid.uuid4())[:8],
                        "type": "video",
                        "file_id": fwd.video.file_id,
                        "file_unique_id": f_uid,
                        "signature": sig,
                        "duration": int(fwd.video.duration or 0),
                        "added_ts": int(time.time())
                    })
                    if f_uid:
                        existing_uids.add(f_uid)
                    if sig:
                        existing_sigs.add(sig)
                    stock_added += 1
                elif fwd.content_type == "photo" and fwd.photo:
                    ph = fwd.photo[-1]
                    f_uid = getattr(ph, "file_unique_id", "") or ""
                    sig = f"p_{getattr(ph, 'width', 0)}x{getattr(ph, 'height', 0)}_{getattr(ph, 'file_size', 0)}"
                    if (f_uid and f_uid in existing_uids) or (sig and sig in existing_sigs):
                        continue
                    pool.append({
                        "id": str(uuid.uuid4())[:8],
                        "type": "photo",
                        "file_id": ph.file_id,
                        "file_unique_id": f_uid,
                        "signature": sig,
                        "duration": 0,
                        "added_ts": int(time.time())
                    })
                    if f_uid:
                        existing_uids.add(f_uid)
                    if sig:
                        existing_sigs.add(sig)
                    stock_added += 1
            except Exception:
                pass

        data["source_pool"] = pool
        data["last_scanned_stock_mid"] = end_s - 1 if end_s > last_s + 1 else latest_stk_mid - 1
    except Exception as e:
        print("Silent Stock sync skip:", e)

    if vip_added > 0 or stock_added > 0:
        add_log(data, f"Silent Auto-Sync: +{vip_added} VIP indexed, +{stock_added} old Stock videos added.")
    save_data(data)
    return vip_added, stock_added

# ==========================================
# 4. STRICT <=15s CLOUD VIDEO TRIMMER (SILENT — NO VIDEO SENT TO ADMIN)
# ==========================================
def prepare_short_demo_clip(file_id, duration_sec, stock_ch_str):
    if 0 < duration_sec <= 15:
        return file_id, False

    if not stock_ch_str:
        return None, False

    clip_len = 15
    max_start = max(0, int(duration_sec) - clip_len - 1)
    start_sec = random.randint(0, max_start) if max_start > 0 else 0

    in_path = None
    out_path = None
    try:
        file_info = bot.get_file(file_id)
        if not file_info.file_path:
            return None, False

        downloaded_bytes = bot.download_file(file_info.file_path)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as f_in:
            f_in.write(downloaded_bytes)
            in_path = f_in.name

        out_path = in_path + "_15s.mp4"
        cmd = [
            FFMPEG_BIN, "-y",
            "-ss", str(start_sec),
            "-i", in_path,
            "-t", str(clip_len),
            "-c", "copy",
            "-movflags", "+faststart",
            out_path
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)

        if os.path.exists(out_path) and os.path.getsize(out_path) > 10000:
            # Upload silently into Stock channel and delete immediately so Admin chat stays 100% clean!
            with open(out_path, "rb") as vf:
                sent_msg = bot.send_video(int(stock_ch_str), vf, disable_notification=True)
            new_fid = sent_msg.video.file_id
            try:
                bot.delete_message(int(stock_ch_str), sent_msg.message_id)
            except Exception:
                pass
            return new_fid, True
    except Exception as e:
        print("Cloud trim skipped:", e)
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
    return None, False

# ==========================================
# 5. DAILY SHORT DEMO ROTATION (CUSTOM ADMIN COUNT)
# ==========================================
def perform_daily_demo_rotation(data, force=False):
    now = int(time.time())
    if not force:
        if not data.get("auto_daily_demo", True):
            return False
        last_rot = int(data.get("last_rotation_ts", 0))
        if now - last_rot < 86400:
            return False

    pool = [p for p in data.get("source_pool", []) if p.get("type") == "video"]
    if not pool:
        return False

    used_ids = set(data.get("used_demo_pool_ids", []))
    fresh_candidates = [p for p in pool if p.get("id") not in used_ids]

    target_count = max(1, min(30, int(data.get("daily_demo_target", 12))))
    if len(fresh_candidates) < target_count:
        used_ids = set()
        fresh_candidates = list(pool)

    random.shuffle(fresh_candidates)
    stock_ch_str = str(data.get("stock_channel_id", "")).strip()

    new_demos = []
    trimmed_cnt = 0

    for item in fresh_candidates:
        if len(new_demos) >= target_count:
            break
        orig_fid = item["file_id"]
        dur = int(item.get("duration", 0))

        short_fid, was_trimmed = prepare_short_demo_clip(orig_fid, dur, stock_ch_str)
        if not short_fid:
            continue

        if was_trimmed:
            trimmed_cnt += 1

        new_demos.append({
            "id": str(uuid.uuid4())[:8],
            "pool_id": item["id"],
            "type": "video",
            "file_id": short_fid,
            "duration": 15,
            "added_ts": now
        })
        used_ids.add(item["id"])

    if new_demos:
        data["demos"] = new_demos
        data["used_demo_pool_ids"] = list(used_ids)
        data["last_rotation_ts"] = now
        data["stats"]["demos_trimmed"] = int(data["stats"].get("demos_trimmed", 0)) + trimmed_cnt
        add_log(data, f"Demo Updated: {len(new_demos)} short <=15s 4K clips ({trimmed_cnt} trimmed).")
        save_data(data)
        return True
    return False

# ==========================================
# 6. VIP CHANNEL UPLOADER (STRICT ANTI-DUPLICATE CHECK)
# ==========================================
def upload_batch_to_vip(data, count):
    vip_id = str(data.get("vip_channel_id", "")).strip()
    if not vip_id:
        return 0, 0, "VIP Channel ID set nahi hai!"

    pool = data.get("source_pool", [])
    if not pool:
        return 0, 0, "Stock Channel pool abhi sync ho raha hai, thodi der baad try karein."

    posted_ids = set(data.get("vip_posted_pool_ids", []))
    candidates = [p for p in pool if p.get("id") not in posted_ids]

    uploaded = 0
    skipped_dups = 0

    for item in candidates:
        if uploaded >= count:
            break

        if is_already_in_vip(data, item):
            posted_ids.add(item["id"])
            skipped_dups += 1
            data["stats"]["duplicates_blocked"] = int(data["stats"].get("duplicates_blocked", 0)) + 1
            continue

        try:
            if item["type"] == "video":
                bot.send_video(int(vip_id), item["file_id"], protect_content=True)
            elif item["type"] == "photo":
                bot.send_photo(int(vip_id), item["file_id"], protect_content=True)
            posted_ids.add(item["id"])
            register_item_in_vip(data, item)
            uploaded += 1
            time.sleep(0.35)
        except Exception as e:
            add_log(data, f"VIP Batch Upload Error: {e}")
            break

    data["vip_posted_pool_ids"] = list(posted_ids)
    data["stats"]["vip_uploaded"] = int(data["stats"].get("vip_uploaded", 0)) + uploaded
    add_log(data, f"VIP Upload: {uploaded} uploaded, {skipped_dups} duplicates skipped.")
    save_data(data)
    return uploaded, skipped_dups, None

# ==========================================
# 7. LIVE CHANNEL WATCHER (STOCK & VIP SYNC)
# ==========================================
@bot.channel_post_handler(content_types=["video", "photo"])
@bot.message_handler(func=lambda m: m.chat.type in ["group", "supergroup"], content_types=["video", "photo"])
def handle_channel_posts(message):
    data = load_data()
    chat_str = str(message.chat.id)
    stock_id = str(data.get("stock_channel_id", "")).strip()
    vip_id = str(data.get("vip_channel_id", "")).strip()

    if vip_id and chat_str == vip_id:
        if message.content_type == "video" and message.video:
            f_uid, sig = build_video_signature(message.video)
            register_item_in_vip(data, {"file_unique_id": f_uid, "signature": sig})
            save_data(data)
        elif message.content_type == "photo" and message.photo:
            ph = message.photo[-1]
            f_uid = getattr(ph, "file_unique_id", "") or ""
            sig = f"p_{getattr(ph, 'width', 0)}x{getattr(ph, 'height', 0)}_{getattr(ph, 'file_size', 0)}"
            register_item_in_vip(data, {"file_unique_id": f_uid, "signature": sig})
            save_data(data)
        return

    if not stock_id or chat_str != stock_id:
        return

    now = int(time.time())
    pool = data.get("source_pool", [])
    item_id = str(uuid.uuid4())[:8]

    if message.content_type == "video" and message.video:
        fid = message.video.file_id
        f_uid, sig = build_video_signature(message.video)
        dur = int(message.video.duration or 0)

        new_item = {
            "id": item_id,
            "type": "video",
            "file_id": fid,
            "file_unique_id": f_uid,
            "signature": sig,
            "duration": dur,
            "added_ts": now
        }
        pool.append(new_item)
        data["source_pool"] = pool

        if vip_id and data.get("auto_vip_instant_forward", True):
            if is_already_in_vip(data, new_item):
                data["stats"]["duplicates_blocked"] = int(data["stats"].get("duplicates_blocked", 0)) + 1
            else:
                try:
                    bot.send_video(int(vip_id), fid, protect_content=True)
                    posted = set(data.get("vip_posted_pool_ids", []))
                    posted.add(item_id)
                    data["vip_posted_pool_ids"] = list(posted)
                    register_item_in_vip(data, new_item)
                    data["stats"]["vip_uploaded"] = int(data["stats"].get("vip_uploaded", 0)) + 1
                except Exception as e:
                    add_log(data, f"VIP Auto-Forward Error: {e}")

    elif message.content_type == "photo" and message.photo:
        ph = message.photo[-1]
        fid = ph.file_id
        f_uid = getattr(ph, "file_unique_id", "") or ""
        sig = f"p_{getattr(ph, 'width', 0)}x{getattr(ph, 'height', 0)}_{getattr(ph, 'file_size', 0)}"
        pool.append({
            "id": item_id,
            "type": "photo",
            "file_id": fid,
            "file_unique_id": f_uid,
            "signature": sig,
            "duration": 0,
            "added_ts": now
        })
        data["source_pool"] = pool

    save_data(data)

# ==========================================
# 8. USER-LOCKED INVITE LINK & ADMIN FREE ENTRY
# ==========================================
def issue_user_locked_vip_link(uid_str, plan_key, source_label="Razorpay", is_admin_entry=False):
    data = load_data()
    plan = data["plans"].get(plan_key, data["plans"]["silver"])
    days = int(plan.get("days", 30))
    now = int(time.time())

    if not is_admin_entry:
        if uid_str not in data["users"]:
            data["users"][uid_str] = {
                "name": "VIP User",
                "plan": None,
                "plan_key": None,
                "expiry": 0,
                "kicked": False,
                "viewed_demos": []
            }
        current_exp = int(data["users"][uid_str].get("expiry", 0))
        base_time = current_exp if current_exp > now else now
        new_expiry = base_time + (days * 86400)

        data["users"][uid_str]["plan"] = plan["name"]
        data["users"][uid_str]["plan_key"] = plan_key
        data["users"][uid_str]["expiry"] = new_expiry
        data["users"][uid_str]["kicked"] = False

        if source_label == "Razorpay":
            data["stats"]["razorpay_paid"] = int(data["stats"].get("razorpay_paid", 0)) + 1
        else:
            data["stats"]["binance_paid"] = int(data["stats"].get("binance_paid", 0)) + 1

    vip_ch = str(data.get("vip_channel_id", "")).strip() or plan.get("channel_id", "").strip()
    if not vip_ch:
        save_data(data)
        try:
            bot.send_message(int(uid_str), "⚠️ VIP Channel ID abhi set nahi hai! Pehle /admin se VIP Channel ID set karein.")
        except Exception:
            pass
        return

    try:
        bot.unban_chat_member(int(vip_ch), int(uid_str))
    except Exception:
        pass

    try:
        inv = bot.create_chat_invite_link(
            int(vip_ch),
            name=f"{'ADMIN' if is_admin_entry else 'VIP'}_{uid_str}",
            creates_join_request=True
        )
        raw_invite = inv.invite_link
    except Exception as e:
        save_data(data)
        try:
            bot.send_message(int(uid_str), f"⚠️ VIP Invite Link Error: <code>{e}</code>")
        except Exception:
            pass
        return

    if is_admin_entry:
        msg_text = (
            f"👑 <b>Admin Free VIP Channel Entry Link</b>\n\n"
            f"🔗 {raw_invite}\n\n"
            f"<i>Bina payment ke join karein — aapki Admin ID ({uid_str}) auto-approve ho jayegi aur link delete ho jayega!</i>"
        )
    else:
        msg_text = (
            f"🎉 <b>Payment Verified ({source_label})! VIP Activated</b>\n\n"
            f"📦 <b>Plan:</b> {plan['name']}\n"
            f"⏳ <b>Validity:</b> {days} Days (Auto-remove after expiry)\n\n"
            f"🔗 <b>Your Personal VIP Channel Link:</b>\n{raw_invite}\n\n"
            f"🔒 <i>Yeh link sirf aapki ID ({uid_str}) ke liye locked hai. Join karte hi link automatically delete ho jayega!</i>"
        )

    try:
        sent = bot.send_message(int(uid_str), msg_text, protect_content=not is_admin_entry)
        data["user_locks"][uid_str] = {
            "channel_id": vip_ch,
            "invite_link": raw_invite,
            "chat_id": int(uid_str),
            "message_id": sent.message_id,
            "joined": False,
            "created_ts": now
        }
        save_data(data)
    except Exception:
        save_data(data)

@bot.chat_join_request_handler()
def verify_and_approve_vip_join(req):
    data = load_data()
    uid_str = str(req.from_user.id)
    chat_id_str = str(req.chat.id)
    lock_info = data.get("user_locks", {}).get(uid_str)

    allowed = is_admin(req.from_user.id, data) or (
        lock_info and str(lock_info.get("channel_id", "")) == chat_id_str and is_premium(uid_str, data)
    )

    if allowed:
        try:
            bot.approve_chat_join_request(req.chat.id, req.from_user.id)
            if lock_info:
                inv_link = lock_info.get("invite_link", "")
                if inv_link:
                    try:
                        bot.revoke_chat_invite_link(req.chat.id, inv_link)
                    except Exception:
                        pass
                m_chat = lock_info.get("chat_id")
                m_id = lock_info.get("message_id")
                if m_chat and m_id:
                    try:
                        bot.delete_message(int(m_chat), int(m_id))
                    except Exception:
                        pass
                del data["user_locks"][uid_str]

            add_log(data, f"User {uid_str} verified & joined VIP Channel -> Invite link deleted")
            save_data(data)
            bot.send_message(req.from_user.id, "✅ <b>VIP Channel Join Verified!</b> Security ke liye link delete kar diya gaya hai.")
        except Exception as e:
            print("Approve join error:", e)
    else:
        try:
            bot.decline_chat_join_request(req.chat.id, req.from_user.id)
        except Exception:
            pass

# ==========================================
# 9. BACKGROUND WORKER: SILENT AUTO-SYNC, EXPIRY KICK, SUBAH-SHAAM DRIP, DEMO ROTATION
# ==========================================
last_backup_ts = 0
last_health_ts = 0

def background_maintenance_worker():
    global last_backup_ts, last_health_ts
    while True:
        try:
            data = load_data()
            now = int(time.time())
            changed = False

            # 1. Silent automatic background sync of old Stock & VIP videos (no video ever sent to Admin)
            silent_background_channel_sync(data, batch_limit=35)
            data = load_data()

            # 2. Auto-kick expired users (never kick admins)
            for uid_str, uinfo in list(data.get("users", {}).items()):
                if is_admin(int(uid_str), data):
                    continue
                exp = int(uinfo.get("expiry", 0))
                kicked = uinfo.get("kicked", False)

                if exp > 0 and exp <= now and not kicked:
                    vip_main = str(data.get("vip_channel_id", "")).strip()
                    if vip_main:
                        try:
                            bot.ban_chat_member(int(vip_main), int(uid_str))
                            bot.unban_chat_member(int(vip_main), int(uid_str))
                        except Exception:
                            pass

                    data["users"][uid_str]["kicked"] = True
                    data["users"][uid_str]["plan"] = None
                    data["users"][uid_str]["plan_key"] = None
                    changed = True
                    add_log(data, f"User {uid_str} expired -> Auto-removed from VIP channel")

                    try:
                        bot.send_message(
                            int(uid_str),
                            "⏳ <b>Aapki VIP Membership Khatam Ho Gayi Hai!</b>\n\n"
                            "Dobara VIP join karne ke liye neeche se apna plan chunein:",
                            reply_markup=plans_keyboard(data)
                        )
                    except Exception:
                        pass

            if changed:
                save_data(data)

            # 3. Subah-Shaam Scheduled VIP Upload (6:00 AM to 10:00 PM IST)
            ist_now = get_ist_now()
            today_str = ist_now.strftime("%Y-%m-%d")
            if data.get("vip_schedule_date") != today_str:
                data["vip_schedule_date"] = today_str
                data["vip_scheduled_today_count"] = 0
                save_data(data)

            sched_target = int(data.get("vip_daily_schedule_target", 0))
            sched_done = int(data.get("vip_scheduled_today_count", 0))
            if sched_target > 0 and sched_done < sched_target and (6 <= ist_now.hour < 22):
                interval_sec = max(120, 57600 // sched_target)
                if now - int(data.get("last_vip_drip_ts", 0)) >= interval_sec:
                    up_cnt, _, _ = upload_batch_to_vip(data, 1)
                    if up_cnt > 0:
                        data = load_data()
                        data["vip_scheduled_today_count"] = int(data.get("vip_scheduled_today_count", 0)) + up_cnt
                        data["last_vip_drip_ts"] = now
                        save_data(data)

            # 4. Daily Short Demo Rotation
            perform_daily_demo_rotation(data, force=False)

            # 5. Health Alert Check every 10 mins
            if now - last_health_ts > 600:
                last_health_ts = now
                me = bot.get_me()
                for label, ch_key in [("VIP Channel", "vip_channel_id"), ("Stock Channel", "stock_channel_id")]:
                    ch_val = str(data.get(ch_key, "")).strip()
                    if ch_val:
                        try:
                            member = bot.get_chat_member(int(ch_val), me.id)
                            if member.status not in ["administrator", "creator"] and OWNER_ID:
                                bot.send_message(OWNER_ID, f"🚨 <b>ALERT:</b> {label} (<code>{ch_val}</code>) mein bot ki Admin permission hat gayi hai!")
                        except Exception as e:
                            if OWNER_ID:
                                bot.send_message(OWNER_ID, f"🚨 <b>ALERT:</b> {label} (<code>{ch_val}</code>) disconnect ho gaya hai!\nError: <code>{e}</code>")

            # 6. Auto Backup every 6 hours
            if now - last_backup_ts > 21600 and OWNER_ID and os.path.exists(DATA_FILE):
                last_backup_ts = now
                try:
                    with open(DATA_FILE, "rb") as bf:
                        bot.send_document(OWNER_ID, bf, caption="💾 <b>Auto Backup</b> (Restore karne ke liye bot mein wapas bhejein)", disable_notification=True)
                except Exception:
                    pass

        except Exception as e:
            print("Maintenance worker error:", e)
        time.sleep(45)

# ==========================================
# 10. KEYBOARDS & MENUS
# ==========================================
def main_menu_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton("💎 Buy Membership (Razorpay QR / UPI)", callback_data="buy_membership"),
        types.InlineKeyboardButton("🎬 Watch Free Demo (Short 4K Clips)", callback_data="watch_demo"),
        types.InlineKeyboardButton("💵 Pay via Binance USDT ($15 / 30 Days)", callback_data="pay_usdt"),
        types.InlineKeyboardButton("👤 My Subscription Status", callback_data="my_status")
    )
    return kb

def plans_keyboard(data):
    kb = types.InlineKeyboardMarkup(row_width=1)
    for key, plan in data["plans"].items():
        btn_text = f"{plan['name']} — ₹{plan['price']}"
        kb.add(types.InlineKeyboardButton(btn_text, callback_data=f"select_plan_{key}"))
    kb.add(types.InlineKeyboardButton("💵 Pay $15 via Binance USDT (30 Days)", callback_data="pay_usdt"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Menu", callback_data="back_home"))
    return kb

def admin_keyboard(caller_id, data):
    auto_demo = "ON ✅" if data.get("auto_daily_demo", True) else "OFF ❌"
    auto_sync = "ON ✅" if data.get("auto_channel_sync", True) else "OFF ❌"
    auto_vip = "ON ✅" if data.get("auto_vip_instant_forward", True) else "OFF ❌"
    lock_st = "ON 🔒" if data.get("one_time_demo_lock", True) else "OFF 🔓"
    sched_tgt = data.get("vip_daily_schedule_target", 50)
    demo_tgt = data.get("daily_demo_target", 12)

    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton("🔗 Get Masked User Invite Link (No Original Link)", callback_data="adm_share_bot_link"),
        types.InlineKeyboardButton(f"🎬 Set Demo Video Count ({demo_tgt} videos)", callback_data="adm_set_demo_count"),
        types.InlineKeyboardButton(f"🔍 Auto Silent Stock & VIP Sync: {auto_sync}", callback_data="adm_toggle_auto_sync"),
        types.InlineKeyboardButton("👑 Get Admin VIP Entry Link (Free Entry)", callback_data="adm_free_vip_entry"),
        types.InlineKeyboardButton("🚀 Upload X Videos to VIP Now (Instant 100/200)", callback_data="adm_vip_instant_batch"),
        types.InlineKeyboardButton(f"🌅 Set Subah-Shaam VIP Target ({sched_tgt}/day)", callback_data="adm_vip_schedule_target"),
        types.InlineKeyboardButton("📥 Set Stock Channel ID", callback_data="adm_set_stock_ch"),
        types.InlineKeyboardButton("📢 Set VIP Channel ID", callback_data="adm_set_vip_ch"),
        types.InlineKeyboardButton(f"⚡ Live Stock -> VIP Forward: {auto_vip}", callback_data="adm_toggle_auto_vip"),
        types.InlineKeyboardButton(f"🤖 Auto Daily Short Demos: {auto_demo}", callback_data="adm_toggle_auto_demo"),
        types.InlineKeyboardButton(f"👁️ 1-Time Demo Lock: {lock_st}", callback_data="adm_toggle_lock"),
        types.InlineKeyboardButton("🔄 Refresh Today's Demos Now", callback_data="adm_rotate_now"),
        types.InlineKeyboardButton("📊 Full Activity, Payments & Stock Report", callback_data="adm_full_report"),
        types.InlineKeyboardButton("✅ Approve Binance $15 Payment (UserID)", callback_data="adm_approve_crypto"),
        types.InlineKeyboardButton("💵 Set Binance USDT Address", callback_data="adm_set_usdt"),
        types.InlineKeyboardButton("🖼️ Set Custom Binance QR Photo", callback_data="adm_set_usdt_qr"),
        types.InlineKeyboardButton("💾 Download Instant Backup Now", callback_data="adm_backup_now")
    )
    if is_owner(caller_id):
        kb.add(
            types.InlineKeyboardButton("🛡️ Add Sub-Admin (Owner Only)", callback_data="own_add_admin"),
            types.InlineKeyboardButton("❌ Remove Sub-Admin (Owner Only)", callback_data="own_del_admin"),
            types.InlineKeyboardButton("🚫 Ban / Kick User (Owner Only)", callback_data="own_ban_user")
        )
    return kb

# ==========================================
# 11. COMMANDS & CLEAN DEMO DELIVERY
# ==========================================
def register_bot_commands():
    try:
        commands = [
            types.BotCommand("start", "Open Main Menu"),
            types.BotCommand("plans", "Buy VIP Membership (UPI QR / Binance)"),
            types.BotCommand("demo", "Watch Free Short 4K Demos"),
            types.BotCommand("usdt", "Pay $15 via Binance USDT"),
            types.BotCommand("status", "Check My VIP Validity"),
            types.BotCommand("admin", "Admin Control Panel")
        ]
        bot.set_my_commands(commands)
    except Exception as e:
        print("Command set error:", e)

def ensure_user(message, data):
    uid = str(message.from_user.id)
    if uid not in data["users"]:
        data["users"][uid] = {
            "name": message.from_user.first_name or "User",
            "plan": None,
            "plan_key": None,
            "expiry": 0,
            "kicked": False,
            "viewed_demos": []
        }
        save_data(data)

def check_banned(uid, data):
    return int(uid) in [int(x) for x in data.get("banned_users", [])] and not is_owner(uid)

@bot.message_handler(commands=["start"])
def cmd_start(message):
    if message.chat.type != "private" or is_spamming(message.from_user.id):
        return
    data = load_data()
    if check_banned(message.from_user.id, data):
        return
    ensure_user(message, data)

    # Check if user came via masked /join/<code> link (?start=demo or ?start=vip)
    parts = message.text.split(maxsplit=1)
    param = parts[1].strip().lower() if len(parts) > 1 else ""
    if param == "demo":
        send_all_demos_clean(message.chat.id, str(message.from_user.id), data)
        return
    elif param == "vip":
        bot.send_message(message.chat.id, "💎 <b>Select Your VIP Membership Plan:</b>", reply_markup=plans_keyboard(data))
        return

    bot.send_message(
        message.chat.id,
        f"👋 <b>Welcome {message.from_user.first_name}!</b>\n\n"
        "🎬 <b>Good Video Studio — 4K VIP Membership Portal</b>\n"
        "Instant automatic access via Razorpay UPI QR or Binance USDT ($15/month).\n\n"
        "👇 Choose an option below:",
        reply_markup=main_menu_keyboard()
    )

@bot.message_handler(commands=["plans"])
def cmd_plans(message):
    if message.chat.type != "private":
        return
    data = load_data()
    ensure_user(message, data)
    bot.send_message(message.chat.id, "💎 <b>Select Your VIP Membership Plan:</b>", reply_markup=plans_keyboard(data))

@bot.message_handler(commands=["demo"])
def cmd_demo(message):
    if message.chat.type != "private":
        return
    data = load_data()
    ensure_user(message, data)
    send_all_demos_clean(message.chat.id, str(message.from_user.id), data)

@bot.message_handler(commands=["usdt"])
def cmd_usdt(message):
    if message.chat.type != "private":
        return
    data = load_data()
    ensure_user(message, data)
    send_usdt_to_user(message.chat.id, str(message.from_user.id), data)

@bot.message_handler(commands=["status"])
def cmd_status(message):
    if message.chat.type != "private":
        return
    data = load_data()
    ensure_user(message, data)
    send_status_to_user(message.chat.id, str(message.from_user.id), data)

@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    if message.chat.type != "private":
        return
    data = load_data()
    if not is_admin(message.from_user.id, data):
        return
    data["admin_state"] = {}
    save_data(data)
    role_label = "👑 MAIN OWNER" if is_owner(message.from_user.id) else "🛡️ SUB-ADMIN"
    bot.send_message(
        message.chat.id,
        f"⚙️ <b>Admin Control Panel ({role_label})</b>\n"
        f"📦 Stock Pool: <b>{len(data.get('source_pool', []))}</b> | VIP Indexed: <b>{len(data.get('vip_known_signatures', []))}</b>\n"
        f"🎬 Active Demos: <b>{len(data.get('demos', []))}/{data.get('daily_demo_target', 12)}</b> | 🌅 Subah-Shaam: <b>{data.get('vip_scheduled_today_count', 0)}/{data.get('vip_daily_schedule_target', 50)}</b>",
        reply_markup=admin_keyboard(message.from_user.id, data)
    )

def send_all_demos_clean(cid, uid_str, data):
    demos = data.get("demos", [])
    if not demos:
        bot.send_message(cid, "📭 Abhi aaj ke short demo clips load ho rahe hain, thodi der baad try karein!")
        return

    user_is_admin = is_admin(int(uid_str), data)
    premium = is_premium(uid_str, data)
    lock_enabled = data.get("one_time_demo_lock", True)
    protect_flag = not user_is_admin

    user_rec = data["users"].get(uid_str, {})
    viewed = user_rec.get("viewed_demos", [])

    unseen = []
    for idx, item in enumerate(demos):
        d_id = item.get("id", f"demo_{idx}")
        if premium or (not lock_enabled) or (d_id not in viewed):
            unseen.append((d_id, item))

    if not unseen:
        bot.send_message(
            cid,
            "🔒 <b>Aaj Ke Saare Free Demos Lock Ho Chuke Hain!</b>\n\n"
            "Full Length 4K VIP Channel access ke liye neeche se subscription lein:",
            reply_markup=plans_keyboard(data)
        )
        return

    sent_count = 0
    for d_id, item in unseen:
        try:
            bot.send_video(cid, item["file_id"], protect_content=protect_flag)
            if lock_enabled and not premium:
                viewed.append(d_id)
            sent_count += 1
        except Exception as e:
            print("Clean demo send error:", e)

    if sent_count > 0:
        if lock_enabled and not premium:
            data["users"][uid_str]["viewed_demos"] = list(set(viewed))
        save_data(data)

        end_kb = types.InlineKeyboardMarkup(row_width=1)
        end_kb.add(
            types.InlineKeyboardButton("💎 Buy VIP Membership (Razorpay QR / UPI)", callback_data="buy_membership"),
            types.InlineKeyboardButton("💵 Pay $15 via Binance USDT (30 Days)", callback_data="pay_usdt")
        )
        bot.send_message(
            cid,
            "🔥 <b>Full Length 4K Videos Dekhne Ke Liye VIP Membership Lein!</b>\n\n"
            "💳 <b>Indian UPI / QR Code:</b> ₹399 (30 Days)\n"
            "💵 <b>Binance USDT (TRC20):</b> $15 (30 Days)\n\n"
            "👇 Instant VIP access paane ke liye neeche tap karein:",
            reply_markup=end_kb
        )

def send_status_to_user(cid, uid_str, data):
    if is_admin(int(uid_str), data):
        bot.send_message(cid, "👑 <b>Admin / Owner Account</b> — Aapke liye VIP access lifetime free hai!", reply_markup=main_menu_keyboard())
        return
    user_info = data["users"].get(uid_str, {})
    expiry = int(user_info.get("expiry", 0))
    now = int(time.time())
    if expiry > now:
        days_left = max(1, (expiry - now) // 86400)
        hours_left = ((expiry - now) % 86400) // 3600
        status_msg = (
            f"✅ <b>Active VIP Membership</b>\n\n"
            f"📦 <b>Plan:</b> {user_info.get('plan', 'VIP')}\n"
            f"⏳ <b>Time Left:</b> {days_left} Days, {hours_left} Hours"
        )
    else:
        status_msg = "❌ <b>No Active Membership</b>\n\nBuy a plan to unlock instant 4K VIP access!"
    bot.send_message(cid, status_msg, reply_markup=main_menu_keyboard())

def send_usdt_to_user(cid, uid_str, data):
    usdt = data.get("usdt_address", DEFAULT_USDT_WALLET).strip()
    qr_file_id = data.get("usdt_qr_file_id", "").strip()
    caption_text = (
        "💵 <b>Binance USDT Payment — $15 (30 Days VIP)</b>\n\n"
        "📷 <b>Scan QR Code above</b> OR tap below to copy Wallet Address:\n\n"
        f"<code>{usdt}</code>\n\n"
        "💰 <b>Amount:</b> <code>15 USDT</code>\n"
        "⚠️ <b>Network:</b> Tron (TRC20) only\n\n"
        f"📩 Payment ke baad screenshot aur apni ID (<code>{uid_str}</code>) Admin ko bhejein — verify hote hi aapko aapki ID par locked VIP channel link mil jayega!"
    )
    if qr_file_id:
        bot.send_photo(cid, qr_file_id, caption=caption_text, reply_markup=main_menu_keyboard())
    else:
        qr_bio = generate_qr_image(usdt, "binance_usdt_qr.png")
        bot.send_photo(cid, qr_bio, caption=caption_text, reply_markup=main_menu_keyboard())

# ==========================================
# 12. CALLBACK HANDLERS
# ==========================================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    if is_spamming(call.from_user.id):
        bot.answer_callback_query(call.id)
        return

    data = load_data()
    uid_int = call.from_user.id
    uid = str(uid_int)
    cid = call.message.chat.id
    mid = call.message.message_id

    if check_banned(uid_int, data):
        bot.answer_callback_query(call.id, "🚫 Aapko ban kiya gaya hai.", show_alert=True)
        return

    if call.data == "back_home":
        bot.send_message(cid, "👇 <b>Main Menu:</b> Choose an option below:", reply_markup=main_menu_keyboard())

    elif call.data == "buy_membership":
        bot.send_message(cid, "💎 <b>Select Your VIP Membership Plan:</b>", reply_markup=plans_keyboard(data))

    elif call.data.startswith("select_plan_"):
        plan_key = call.data.replace("select_plan_", "")
        plan = data["plans"].get(plan_key)
        if not plan or not rzp_client:
            bot.answer_callback_query(call.id, "Razorpay configure nahi hai!", show_alert=True)
            return

        bot.answer_callback_query(call.id, "Generating Razorpay UPI QR Code...")
        try:
            payment_link_data = {
                "amount": int(plan["price"]) * 100,
                "currency": "INR",
                "accept_partial": False,
                "description": f"{plan_key.upper()} E-Book Pass - User {uid}",
                "customer": {
                    "name": f"Reader {uid}",
                    "contact": "+919876543210",
                    "email": f"user{uid}@example.com"
                },
                "notify": {"sms": False, "email": False},
                "reminder_enable": False,
                "notes": {"telegram_user_id": uid, "plan_key": plan_key},
                "callback_url": f"{RENDER_URL}/payment-success",
                "callback_method": "get"
            }
            response = rzp_client.payment_link.create(payment_link_data)
            short_url = response.get("short_url")

            rzp_qr_bio = generate_qr_image(short_url, "razorpay_pay_qr.png")
            pay_kb = types.InlineKeyboardMarkup(row_width=1)
            pay_kb.add(
                types.InlineKeyboardButton(f"💳 Open Razorpay Pay Page (₹{plan['price']})", url=short_url),
                types.InlineKeyboardButton("⬅️ Change Plan", callback_data="buy_membership")
            )

            bot.send_photo(
                cid,
                rzp_qr_bio,
                caption=(
                    f"📷 <b>Scan Razorpay QR Code to Pay ₹{plan['price']}</b>\n\n"
                    f"📦 <b>Plan:</b> {plan['name']}\n"
                    f"⏳ <b>Validity:</b> {plan['days']} Days\n\n"
                    "⚡ <i>Kisi bhi UPI app se QR scan karein ya button dabayein. Payment hote hi aapki ID par locked VIP link mil jayega!</i>"
                ),
                reply_markup=pay_kb
            )
        except Exception as e:
            bot.send_message(cid, f"⚠️ Razorpay QR error: {str(e)}")

    elif call.data == "watch_demo":
        bot.answer_callback_query(call.id, "Sending short 4K demos...")
        send_all_demos_clean(cid, uid, data)

    elif call.data == "my_status":
        bot.answer_callback_query(call.id)
        send_status_to_user(cid, uid, data)

    elif call.data == "pay_usdt":
        bot.answer_callback_query(call.id, "Sending Binance USDT QR...")
        send_usdt_to_user(cid, uid, data)

    # --- ADMIN & OWNER CALLBACKS ---
    elif is_admin(uid_int, data):
        if call.data == "adm_share_bot_link":
            bot.answer_callback_query(call.id)
            code_vip = uuid.uuid4().hex[:8]
            code_demo = uuid.uuid4().hex[:8]
            aliases = data.get("invite_aliases", {})
            aliases[code_vip] = "vip"
            aliases[code_demo] = "demo"
            data["invite_aliases"] = aliases
            save_data(data)

            # Masked custom domain redirect links (hides original t.me/bot_username link!)
            masked_vip_url = f"{RENDER_URL}/join/{code_vip}"
            masked_demo_url = f"{RENDER_URL}/join/{code_demo}"

            share_text = (
                "🔗 <b>Masked User Invite Links (Original Bot Link Hidden):</b>\n\n"
                f"🚀 <b>VIP Portal Invite Link:</b>\n<code>{masked_vip_url}</code>\n\n"
                f"🎬 <b>Direct Free Demo Invite Link:</b>\n<code>{masked_demo_url}</code>\n\n"
                "🔒 <i>In links mein original Telegram bot link nahi dikhega — click karte hi user seedha aapke portal mein aa jayega!</i>"
            )
            sk = types.InlineKeyboardMarkup(row_width=1)
            sk.add(
                types.InlineKeyboardButton("📤 Share Masked VIP Link", url=f"https://t.me/share/url?url={masked_vip_url}&text=Watch%20Exclusive%204K%20Videos%20%26%20Free%20Demos!"),
                types.InlineKeyboardButton("⬅️ Back to Menu", callback_data="back_home")
            )
            bot.send_message(cid, share_text, reply_markup=sk)

        elif call.data == "adm_set_demo_count":
            data["admin_state"] = {"action": "set_demo_count", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🎬 Demo mein kitne short videos upload karne hain? Number likh kar bhejein (jaise <code>10</code>, <code>15</code>, ya <code>20</code>):")

        elif call.data == "adm_toggle_auto_sync":
            cur = data.get("auto_channel_sync", True)
            data["auto_channel_sync"] = not cur
            save_data(data)
            bot.answer_callback_query(call.id, f"Auto Silent Stock & VIP Sync ab {'ON' if not cur else 'OFF'} hai!", show_alert=True)
            bot.edit_message_reply_markup(cid, mid, reply_markup=admin_keyboard(uid_int, data))

        elif call.data == "adm_free_vip_entry":
            bot.answer_callback_query(call.id, "Generating Admin VIP entry link...")
            issue_user_locked_vip_link(uid, "diamond", source_label="Admin Free Entry", is_admin_entry=True)

        elif call.data == "adm_vip_instant_batch":
            data["admin_state"] = {"action": "vip_instant_batch", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🚀 VIP Channel mein abhi kitne videos upload karne hain? Number bhejein (jaise <code>100</code> ya <code>200</code> — duplicate videos automatically skip honge):")

        elif call.data == "adm_vip_schedule_target":
            data["admin_state"] = {"action": "vip_schedule_target", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🌅 Subah 6:00 AM se Raat 10:00 PM ke beech daily kitne videos VIP Channel mein upload karne hain? Number bhejein (jaise <code>50</code>, ya band karne ke liye <code>0</code>):")

        elif call.data == "adm_set_stock_ch":
            data["admin_state"] = {"action": "set_stock_ch", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "📥 Apne <b>Stock Video Channel ki ID</b> bhejein (jaise <code>-1001234567890</code>):")

        elif call.data == "adm_set_vip_ch":
            data["admin_state"] = {"action": "set_vip_ch", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "📢 Apne <b>VIP Channel ki ID</b> bhejein (jaise <code>-1001234567890</code>):")

        elif call.data == "adm_toggle_auto_vip":
            cur = data.get("auto_vip_instant_forward", True)
            data["auto_vip_instant_forward"] = not cur
            save_data(data)
            bot.answer_callback_query(call.id, f"Live Stock -> VIP Forward ab {'ON' if not cur else 'OFF'} hai!", show_alert=True)
            bot.edit_message_reply_markup(cid, mid, reply_markup=admin_keyboard(uid_int, data))

        elif call.data == "adm_toggle_auto_demo":
            cur = data.get("auto_daily_demo", True)
            data["auto_daily_demo"] = not cur
            save_data(data)
            bot.answer_callback_query(call.id, f"Auto Daily Short Demos ab {'ON' if not cur else 'OFF'} hai!", show_alert=True)
            bot.edit_message_reply_markup(cid, mid, reply_markup=admin_keyboard(uid_int, data))

        elif call.data == "adm_toggle_lock":
            cur = data.get("one_time_demo_lock", True)
            data["one_time_demo_lock"] = not cur
            save_data(data)
            bot.answer_callback_query(call.id, f"1-Time Demo Lock ab {'ON' if not cur else 'OFF'} hai!", show_alert=True)
            bot.edit_message_reply_markup(cid, mid, reply_markup=admin_keyboard(uid_int, data))

        elif call.data == "adm_rotate_now":
            bot.answer_callback_query(call.id, "Preparing short <=15s demos silently on cloud...")
            ok = perform_daily_demo_rotation(data, force=True)
            if ok:
                bot.send_message(cid, f"✅ Done! <b>{len(data['demos'])}</b> short (<=15s) 4K demo clips taiyar hain.")
            else:
                bot.send_message(cid, "⚠️ Stock pool abhi background mein sync ho raha hai — 1 minute baad try karein.")

        elif call.data == "adm_full_report":
            st = data.get("stats", {})
            now = int(time.time())
            active_vip = sum(1 for u in data["users"].values() if int(u.get("expiry", 0)) > now)
            logs_txt = "\n".join(data.get("activity_logs", [])[-12:]) or "No activity yet."
            report = (
                "📊 <b>Complete Bot Activity & Payment Report</b>\n\n"
                f"👥 <b>Total Users:</b> {len(data['users'])}\n"
                f"💎 <b>Active VIP Members:</b> {active_vip}\n"
                f"💳 <b>Razorpay Payments:</b> {st.get('razorpay_paid', 0)}\n"
                f"💵 <b>Binance $15 Payments:</b> {st.get('binance_paid', 0)}\n"
                f"📥 <b>Stock Pool Videos:</b> {len(data.get('source_pool', []))}\n"
                f"🛡️ <b>VIP Known Videos (No-Repeat):</b> {len(data.get('vip_known_signatures', []))}\n"
                f"🚫 <b>Duplicate Videos Blocked:</b> {st.get('duplicates_blocked', 0)}\n"
                f"🎬 <b>Active Demos:</b> {len(data.get('demos', []))}/{data.get('daily_demo_target', 12)}\n"
                f"🚀 <b>Total VIP Videos Uploaded:</b> {st.get('vip_uploaded', 0)}\n"
                f"🌅 <b>Today Subah-Shaam Progress:</b> {data.get('vip_scheduled_today_count', 0)}/{data.get('vip_daily_schedule_target', 50)}\n\n"
                f"📜 <b>Recent Logs:</b>\n<code>{logs_txt}</code>"
            )
            bot.send_message(cid, report)

        elif call.data == "adm_approve_crypto":
            data["admin_state"] = {"action": "approve_crypto_step1", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "✅ Jis user ne <b>Binance $15 (30 Days)</b> pay kiya hai uski <b>Telegram User ID</b> bhejein:")

        elif call.data == "adm_set_usdt":
            data["admin_state"] = {"action": "set_usdt", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "💵 Apna Binance USDT (TRC20) Wallet Address bhejein:")

        elif call.data == "adm_set_usdt_qr":
            data["admin_state"] = {"action": "set_usdt_qr", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🖼️ Apne Binance USDT QR Code ki photo bhejein:")

        elif call.data == "adm_backup_now":
            bot.answer_callback_query(call.id, "Sending backup file...")
            if os.path.exists(DATA_FILE):
                with open(DATA_FILE, "rb") as bf:
                    bot.send_document(cid, bf, caption="💾 <b>Manual Backup File</b> (Restore karne ke liye is file ko wapas bot mein bhejein)")

        elif call.data == "own_add_admin" and is_owner(uid_int):
            data["admin_state"] = {"action": "own_add_admin", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🛡️ Jis user ko Sub-Admin banana hai uski <b>User ID</b> bhejein:")

        elif call.data == "own_del_admin" and is_owner(uid_int):
            data["admin_state"] = {"action": "own_del_admin", "by": uid_int}
            save_data(data)
            bot.send_message(cid, f"❌ Current Sub-Admins: <code>{data.get('sub_admins', [])}</code>\nJise hatana hai uski <b>User ID</b> bhejein:")

        elif call.data == "own_ban_user" and is_owner(uid_int):
            data["admin_state"] = {"action": "own_ban_user", "by": uid_int}
            save_data(data)
            bot.send_message(cid, "🚫 Jis user ko ban/kick karna hai uski <b>User ID</b> bhejein:")

@bot.message_handler(func=lambda m: m.chat.type == "private", content_types=["document"])
def handle_backup_restore(message):
    if not is_owner(message.from_user.id):
        return
    if message.document.file_name and message.document.file_name.endswith(".json"):
        try:
            f_info = bot.get_file(message.document.file_id)
            raw = bot.download_file(f_info.file_path)
            restored = json.loads(raw.decode("utf-8"))
            if "users" in restored and "plans" in restored:
                save_data(restored)
                bot.reply_to(message, "✅ <b>Backup Successfully Restored!</b>")
        except Exception as e:
            bot.reply_to(message, f"⚠️ Restore failed: {e}")

@bot.message_handler(func=lambda m: m.chat.type == "private", content_types=["text", "photo"])
def handle_admin_inputs(message):
    data = load_data()
    uid_int = message.from_user.id
    if not is_admin(uid_int, data):
        return

    state = data.get("admin_state", {})
    action = state.get("action")
    if not action or state.get("by") != uid_int:
        return

    if action == "set_demo_count" and message.content_type == "text":
        if message.text.strip().isdigit():
            cnt = max(1, min(30, int(message.text.strip())))
            data["daily_demo_target"] = cnt
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"✅ Demo video count <b>{cnt}</b> set ho gaya! Ab <b>🔄 Refresh Today's Demos Now</b> dabakar turant apply kar sakte hain.")

    elif action == "vip_instant_batch" and message.content_type == "text":
        if message.text.strip().isdigit():
            cnt = max(1, min(300, int(message.text.strip())))
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"⏳ Stock se <b>{cnt}</b> unique 4K videos VIP Channel mein upload ho rahe hain (duplicate videos skip honge)...")
            up_cnt, dup_cnt, err = upload_batch_to_vip(data, cnt)
            if err:
                bot.send_message(message.chat.id, f"⚠️ {err}")
            else:
                bot.send_message(message.chat.id, f"✅ Complete! <b>{up_cnt}</b> naye 4K videos VIP Channel mein upload ho gaye (🛡️ <b>{dup_cnt}</b> duplicate videos block kiye gaye).")

    elif action == "vip_schedule_target" and message.content_type == "text":
        if message.text.strip().isdigit():
            cnt = max(0, min(500, int(message.text.strip())))
            data["vip_daily_schedule_target"] = cnt
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"✅ Subah 6 AM se Raat 10 PM ke beech daily <b>{cnt}</b> unique videos upload karne ka schedule set ho gaya!")

    elif action == "set_stock_ch" and message.content_type == "text":
        ch_val = message.text.strip()
        data["stock_channel_id"] = ch_val
        data["last_scanned_stock_mid"] = 0
        data["admin_state"] = {}
        save_data(data)
        bot.reply_to(message, f"✅ <b>Stock Channel ID</b> save ho gayi: <code>{ch_val}</code>\nBot apne aap background mein purane aur naye videos silently check karega!")

    elif action == "set_vip_ch" and message.content_type == "text":
        ch_val = message.text.strip()
        data["vip_channel_id"] = ch_val
        data["last_scanned_vip_mid"] = 0
        for pk in data["plans"]:
            data["plans"][pk]["channel_id"] = ch_val
        data["admin_state"] = {}
        save_data(data)
        bot.reply_to(message, f"✅ <b>VIP Channel ID</b> save ho gayi: <code>{ch_val}</code>\nBot apne aap background mein VIP ke purane videos index karega taaki duplicate kabhi upload na ho!")

    elif action == "approve_crypto_step1" and message.content_type == "text":
        parts = message.text.strip().split()
        if parts and parts[0].isdigit():
            target_uid = parts[0]
            data["admin_state"] = {}
            save_data(data)
            issue_user_locked_vip_link(target_uid, "silver", source_label="Binance $15 USDT")
            bot.reply_to(message, f"✅ User <code>{target_uid}</code> ka <b>Binance $15 (30 Days)</b> plan approve ho gaya!")

    elif action == "set_usdt" and message.content_type == "text":
        data["usdt_address"] = message.text.strip()
        data["usdt_qr_file_id"] = ""
        data["admin_state"] = {}
        save_data(data)
        bot.reply_to(message, "✅ Binance USDT Address update ho gaya!")

    elif action == "set_usdt_qr" and message.content_type == "photo":
        data["usdt_qr_file_id"] = message.photo[-1].file_id
        data["admin_state"] = {}
        save_data(data)
        bot.reply_to(message, "✅ Custom Binance QR Photo save ho gaya!")

    elif action == "own_add_admin" and is_owner(uid_int) and message.content_type == "text":
        if message.text.strip().isdigit():
            target = int(message.text.strip())
            if target not in data["sub_admins"] and target != OWNER_ID:
                data["sub_admins"].append(target)
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"🛡️ User <code>{target}</code> ko Sub-Admin bana diya gaya hai!")

    elif action == "own_del_admin" and is_owner(uid_int) and message.content_type == "text":
        if message.text.strip().isdigit():
            target = int(message.text.strip())
            data["sub_admins"] = [x for x in data["sub_admins"] if int(x) != target]
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"❌ User <code>{target}</code> ko Sub-Admin se hata diya gaya hai!")

    elif action == "own_ban_user" and is_owner(uid_int) and message.content_type == "text":
        if message.text.strip().isdigit():
            target = int(message.text.strip())
            if target != OWNER_ID and target not in data["banned_users"]:
                data["banned_users"].append(target)
                vip_ch = str(data.get("vip_channel_id", "")).strip()
                if vip_ch:
                    try:
                        bot.ban_chat_member(int(vip_ch), target)
                    except Exception:
                        pass
            data["admin_state"] = {}
            save_data(data)
            bot.reply_to(message, f"🚫 User <code>{target}</code> ko ban/kick kar diya gaya hai!")

# ==========================================
# 13. MASKED INVITE REDIRECT + DIGITAL E-BOOK STORE WEBSITE + WEBHOOK
# ==========================================
@app.route("/join/<code>", methods=["GET"])
def masked_bot_invite_redirect(code):
    data = load_data()
    aliases = data.get("invite_aliases", {})
    mode = aliases.get(code, "vip")
    me = bot.get_me()
    uname = me.username or BOT_USERNAME
    return redirect(f"https://t.me/{uname}?start={mode}", code=302)

BASE_STYLE = """
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f8fafc; color: #1e293b; line-height: 1.6; }
  header { background: #0f172a; color: #fff; padding: 24px 20px; text-align: center; }
  header h1 { font-size: 26px; margin-bottom: 6px; }
  header p { color: #94a3b8; font-size: 14px; }
  nav { background: #1e293b; padding: 12px; text-align: center; }
  nav a { color: #e2e8f0; text-decoration: none; margin: 0 12px; font-size: 14px; font-weight: 500; }
  .container { max-width: 960px; margin: 32px auto; padding: 0 16px; }
  .hero { background: #fff; padding: 34px 24px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.05); text-align: center; margin-bottom: 30px; }
  .btn { display: inline-block; background: #0284c7; color: #fff; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: 600; }
  .plans { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 22px; margin-bottom: 32px; }
  .card { background: #fff; border-radius: 12px; padding: 26px; box-shadow: 0 2px 12px rgba(0,0,0,0.05); border-top: 4px solid #0284c7; }
  .price { font-size: 28px; font-weight: 700; color: #0f172a; margin: 12px 0; }
  .card ul { list-style: none; margin: 14px 0 22px; color: #475569; font-size: 14px; }
  .card ul li { padding: 6px 0; }
  .policy-box { background: #fff; padding: 30px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.05); }
  footer { background: #0f172a; color: #94a3b8; text-align: center; padding: 26px 16px; margin-top: 44px; font-size: 13px; }
  footer a { color: #38bdf8; text-decoration: none; margin: 0 8px; }
</style>
"""

def render_page(title, body_html):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title} - Good Video Studio Digital Books</title>
  {BASE_STYLE}
</head>
<body>
  <header>
    <h1>Good Video Studio</h1>
    <p>Digital E-Books, Video Production Guides & Creator Handbooks</p>
  </header>
  <nav>
    <a href="/">Home</a>
    <a href="/about">About Us</a>
    <a href="/terms">Terms & Conditions</a>
    <a href="/privacy">Privacy Policy</a>
    <a href="/refund">Refund Policy</a>
    <a href="/contact">Contact Us</a>
  </nav>
  <div class="container">{body_html}</div>
  <footer>
    <p>&copy; 2026 Good Video Studio (Operated by Mojibul Ali, Assam, India). All rights reserved.</p>
  </footer>
</body>
</html>"""

@app.route("/", methods=["GET"])
def home():
    body = """
    <div class="hero">
      <h2>Digital E-Books & Video Editing Guides Store</h2>
      <p>Explore downloadable PDF e-books, storytelling blueprints, and video editing handbooks with instant online access.</p>
      <a href="#catalog" class="btn">Browse E-Book Editions</a>
    </div>
    <div id="catalog" class="plans">
      <div class="card">
        <h3>Starter E-Book Bundle</h3>
        <div class="price">₹399 <span style="font-size:14px;font-weight:400;color:#64748b;">/ 30 Days</span></div>
        <ul><li>✔ Complete Video Editing Basics E-Book (PDF)</li><li>✔ 30-Day Digital Library Access</li></ul>
        <a href="/contact" class="btn" style="width:100%;text-align:center;">Order Digital Copy</a>
      </div>
      <div class="card" style="border-top-color:#f59e0b;">
        <h3>Creator Pro E-Book Suite</h3>
        <div class="price">₹599 <span style="font-size:14px;font-weight:400;color:#64748b;">/ 60 Days</span></div>
        <ul><li>✔ Advanced Storytelling & Editing Guides</li><li>✔ 60-Day Digital Library Access</li></ul>
        <a href="/contact" class="btn" style="width:100%;text-align:center;background:#d97706;">Order Digital Copy</a>
      </div>
      <div class="card" style="border-top-color:#10b981;">
        <h3>Complete Studio Book Library</h3>
        <div class="price">₹999 <span style="font-size:14px;font-weight:400;color:#64748b;">/ 180 Days</span></div>
        <ul><li>✔ Full Archive of 50+ Digital E-Books</li><li>✔ 180-Day Unlimited Access</li></ul>
        <a href="/contact" class="btn" style="width:100%;text-align:center;background:#059669;">Order Digital Copy</a>
      </div>
    </div>
    """
    return render_page("Home", body), 200

@app.route("/about", methods=["GET"])
def about_page():
    return render_page("About Us", "<div class='policy-box'><h2>About Good Video Studio</h2><p>Good Video Studio is an Indian digital publishing platform operated by Mojibul Ali from Bongaigaon, Assam, India.</p></div>"), 200

@app.route("/terms", methods=["GET"])
def terms_page():
    return render_page("Terms & Conditions", "<div class='policy-box'><h2>Terms & Conditions</h2><p>All e-books and study passes are licensed for personal educational reading only.</p></div>"), 200

@app.route("/privacy", methods=["GET"])
def privacy_page():
    return render_page("Privacy Policy", "<div class='policy-box'><h2>Privacy Policy</h2><p>We respect your privacy and process all payments securely via Razorpay.</p></div>"), 200

@app.route("/refund", methods=["GET"])
def refund_page():
    return render_page("Refund Policy", "<div class='policy-box'><h2>Refund & Cancellation Policy</h2><p>Digital e-books are non-refundable once accessed. Duplicate payments are refunded within 5-7 business days.</p></div>"), 200

@app.route("/contact", methods=["GET"])
def contact_page():
    return render_page("Contact Us", "<div class='policy-box'><h2>Contact Us</h2><p><strong>Business:</strong> Good Video Studio | <strong>Proprietor:</strong> Mojibul Ali | <strong>Address:</strong> Bongaigaon, Assam, India | <strong>Email:</strong> mojibula377@gmail.com | <strong>Phone:</strong> +91 8638 473776</p></div>"), 200

@app.route("/payment-success", methods=["GET"])
def payment_success_page():
    return render_page("Payment Successful", "<div class='hero'><h2 style='color:#059669;'>✅ Payment Successful!</h2><p>Your digital access has been activated automatically.</p></div>"), 200

@app.route("/razorpay-webhook", methods=["POST"])
def razorpay_webhook():
    payload = request.get_data(as_text=True)
    received_sig = request.headers.get("X-Razorpay-Signature", "")
    if RAZORPAY_WEBHOOK_SECRET:
        expected_sig = hmac.new(RAZORPAY_WEBHOOK_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, received_sig):
            return jsonify({"status": "invalid signature"}), 400
    event_data = json.loads(payload)
    if event_data.get("event") == "payment_link.paid":
        notes = event_data.get("payload", {}).get("payment_link", {}).get("entity", {}).get("notes", {})
        uid = str(notes.get("telegram_user_id", ""))
        plan_key = notes.get("plan_key", "silver")
        if uid:
            issue_user_locked_vip_link(uid, plan_key, source_label="Razorpay")
    return jsonify({"status": "ok"}), 200

# ==========================================
# 14. START BOT & FLASK SERVER
# ==========================================
def run_bot():
    register_bot_commands()
    while True:
        try:
            bot.infinity_polling(
                timeout=30,
                long_polling_timeout=30,
                allowed_updates=["message", "channel_post", "callback_query", "chat_join_request"]
            )
        except Exception as e:
            print("Polling error:", e)
            time.sleep(5)

if __name__ == "__main__":
    threading.Thread(target=background_maintenance_worker, daemon=True).start()
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
