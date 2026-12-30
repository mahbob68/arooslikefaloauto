import datetime
import http.cookiejar
import json
import os
import random
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request

# ======================= ۱. تنظیمات اصلی (از متغیرهای محیطی یا مقدار پیش‌فرض) =======================
MY_USER = os.getenv("MYDOT_USER", "").strip()
MY_PASS = os.getenv("MYDOT_PASS", "").strip()

BASE_API = "https://api.mydot.one/mydot/api/v1"

# معیار فعال بودن کاربر و جدید بودن پست (به ساعت)
ACTIVE_MAX_HOURS = float(os.getenv("ACTIVE_MAX_HOURS", "48"))       # کاربر در ۴۸ ساعت اخیر پست گذاشته باشد
POST_MAX_AGE_HOURS = float(os.getenv("POST_MAX_AGE_HOURS", "48"))   # فقط پست‌های جدیدتر از ۴۸ ساعت لایک شوند
EXPLORE_REFRESH_MINUTES = float(os.getenv("EXPLORE_REFRESH_MINUTES", "15"))

# بازه آنفالو کردن کسانی که بعد از چند روز فالو‌بک نداده‌اند
UNFOLLOW_AFTER_DAYS = float(os.getenv("UNFOLLOW_AFTER_DAYS", "3"))   # بعد از چند روز از فالو کردن دوباره چک شود
UNFOLLOW_CHECK_INTERVAL_HOURS = float(os.getenv("UNFOLLOW_CHECK_INTERVAL_HOURS", "6"))

# سقف زمان اجرا و اکشن (0 = نامحدود؛ در GitHub Actions می‌توانید MAX_RUN_MINUTES تنظیم کنید)
MAX_RUN_MINUTES = float(os.getenv("MAX_RUN_MINUTES", "0"))
MAX_ACTIONS_PER_RUN = int(os.getenv("MAX_ACTIONS_PER_RUN", "0"))

# ترتیب چرخشی فعالیت‌ها: لایک پست جدید -> فالو کاربر فعال -> بررسی و آنفالو بدون فالو‌بک پس از چند روز
ACTION_CYCLE = ["like", "follow", "unfollow_check"]

# مکث‌های طبیعی
MIN_DELAY = float(os.getenv("MIN_DELAY", "5.0"))
MAX_DELAY = float(os.getenv("MAX_DELAY", "12.0"))
MIN_SKIP_DELAY = float(os.getenv("MIN_SKIP_DELAY", "1.2"))
MAX_SKIP_DELAY = float(os.getenv("MAX_SKIP_DELAY", "2.8"))
BREAK_EVERY_MIN = int(os.getenv("BREAK_EVERY_MIN", "12"))
BREAK_EVERY_MAX = int(os.getenv("BREAK_EVERY_MAX", "18"))
BREAK_DURATION_MIN = int(os.getenv("BREAK_DURATION_MIN", "25"))
BREAK_DURATION_MAX = int(os.getenv("BREAK_DURATION_MAX", "60"))
PROFILE_VIEW_CHANCE = float(os.getenv("PROFILE_VIEW_CHANCE", "0.30"))

REQUEST_TIMEOUT = 30
NET_CHECK_INTERVAL = 10

BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
FOLLOWED_RECORDS_FILE = os.path.join(BASE_DIR, "followed_records.json")   # {uid: {"username": ..., "followed_at": ts, "last_checked": ts}}
LIKED_FILE = os.path.join(BASE_DIR, "liked_dots.txt")
UNFOLLOWED_FILE = os.path.join(BASE_DIR, "unfollowed_no_followback.txt")
STATS_FILE = os.path.join(BASE_DIR, "follow_stats.json")
STATE_FILE = os.path.join(BASE_DIR, "active_bot_state.json")

COOKIE_FILE = os.path.join(tempfile.gettempdir(), "mydot_active_cookie.txt")

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE

RUN_START_MONO = time.monotonic()


class RunTimeLimitReached(Exception):
    """پایان تمیز نوبت با رسیدن به سقف زمان اجرا"""


def remaining_run_seconds() -> float:
    if MAX_RUN_MINUTES <= 0:
        return 1e9
    return (MAX_RUN_MINUTES * 60.0) - (time.monotonic() - RUN_START_MONO)


def check_time_limit() -> None:
    if remaining_run_seconds() <= 5.0:
        raise RunTimeLimitReached()


def safe_sleep(seconds: float) -> None:
    if seconds <= 0:
        return
    if remaining_run_seconds() <= seconds + 3.0:
        raise RunTimeLimitReached()
    time.sleep(seconds)


def log_out(text: str) -> None:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} IRST] {text}", flush=True)


# ======================= ۲. مدیریت تاریخچه و رکوردهای فالو =======================

def load_json_dict(filepath: str) -> dict:
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_dict(filepath: str, data: dict) -> None:
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_id_set(filepath: str) -> set:
    if not os.path.exists(filepath):
        return set()
    with open(filepath, "r", encoding="utf-8") as f:
        return {line.strip().split()[0] for line in f if line.strip()}


def append_id(filepath: str, item_id: str, target_set: set, label: str = "") -> None:
    if item_id and item_id not in target_set:
        target_set.add(item_id)
        line = f"{item_id} {label}".strip() if label else item_id
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def load_follow_timestamps() -> list:
    if not os.path.exists(STATS_FILE):
        return []
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def record_successful_follow() -> int:
    now_ts = time.time()
    cutoff_24h = now_ts - 86400
    timestamps = load_follow_timestamps()
    timestamps.append(now_ts)
    timestamps = [ts for ts in timestamps if ts >= (now_ts - 7 * 86400)]
    with open(STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(timestamps, f)
    return sum(1 for ts in timestamps if ts >= cutoff_24h)


def get_24h_count() -> int:
    cutoff_24h = time.time() - 86400
    return sum(1 for ts in load_follow_timestamps() if ts >= cutoff_24h)


# ======================= ۳. شبکه و نشست مای‌دات =======================

def is_internet_connected() -> bool:
    try:
        with socket.create_connection(("8.8.8.8", 53), timeout=4):
            return True
    except OSError:
        return False


def wait_for_internet() -> None:
    if is_internet_connected():
        return
    log_out("[NET] اینترنت قطع شد؛ انتظار برای اتصال مجدد...")
    while not is_internet_connected():
        safe_sleep(NET_CHECK_INTERVAL)
    log_out("[NET] اینترنت وصل شد؛ ادامه عملیات...")
    safe_sleep(random.uniform(1.5, 3.0))


class MyDotSession:
    def __init__(self, cookie_path: str):
        self.cookie_path = cookie_path
        self.active_username = MY_USER.strip().lstrip("@")
        self.active_user_id = ""
        self.cj = http.cookiejar.MozillaCookieJar(cookie_path)
        if os.path.exists(cookie_path):
            try:
                self.cj.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
        cookie_handler = urllib.request.HTTPCookieProcessor(self.cj)
        self.opener = urllib.request.build_opener(https_handler, cookie_handler)

    def reset_cookies(self) -> None:
        self.cj.clear()
        if os.path.exists(self.cookie_path):
            try:
                os.remove(self.cookie_path)
            except Exception:
                pass

    def _get_csrf_token(self) -> str:
        for cookie in self.cj:
            if cookie.name in ("csrftoken", "csrf_token"):
                return cookie.value
        return ""

    def save_cookies(self) -> None:
        try:
            self.cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass

    def call_api(self, endpoint: str, method: str = "GET", body: dict = None) -> dict:
        url = endpoint if endpoint.startswith("http") else (BASE_API + endpoint)
        m_up = method.upper()

        for attempt in range(4):
            check_time_limit()
            headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-G998B) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36",
                "Origin": "https://mydot.one",
                "Referer": "https://mydot.one/explore",
            }
            csrf = self._get_csrf_token()
            if csrf:
                headers["X-CSRFToken"] = csrf

            data_bytes = None
            if m_up == "POST":
                headers["Content-Type"] = "application/json"
                data_bytes = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")

            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=m_up)
            try:
                with self.opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    self.save_cookies()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    return {"code": resp.getcode(), "data": parsed, "raw": raw}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                self.save_cookies()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                return {"code": e.code, "data": parsed, "raw": raw}
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] اختلال شبکه ({attempt + 1}/4): {net_err}")
                wait_for_internet()
                safe_sleep(3 * (attempt + 1))

        return {"code": 0, "data": None, "raw": "Network error"}

    def _load_profile_meta(self, prof_res: dict) -> bool:
        if prof_res["code"] == 200 and isinstance(prof_res.get("data"), dict):
            pdata = prof_res["data"]
            uobj = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
            uname = str(uobj.get("username") or "").strip()
            uid = str(uobj.get("id") or "").strip()
            if uname:
                self.active_username = uname
            if uid:
                self.active_user_id = uid
            return True
        return False

    def ensure_login(self, force: bool = False) -> bool:
        if force:
            self.reset_cookies()
        elif os.path.exists(self.cookie_path) and (time.time() - os.path.getmtime(self.cookie_path)) < 43200:
            test = self.call_api("/auth/profile/", "GET")
            if self._load_profile_meta(test):
                log_out(f"[AUTH] نشست قبلی فعال است (@{self.active_username}).")
                return True

        log_out("[AUTH] در حال لاگین به مای‌دات...")
        login_res = self.call_api("/auth/login/", "POST", {
            "identifier": MY_USER,
            "password": MY_PASS,
        })
        if login_res["code"] == 200:
            self._load_profile_meta(self.call_api("/auth/profile/", "GET"))
            log_out(f"[OK] ورود موفق به پیج @{self.active_username}.")
            return True

        log_out(f"[ERR] خطا در لاگین: کد {login_res['code']} | پاسخ: {(login_res.get('raw') or '')[:180]}")
        return False


# ======================= ۴. مدیریت Throttle و تشخیص فعالیت =======================

def is_throttled_response(res: dict) -> bool:
    raw = (res.get("raw") or "").lower()
    return res.get("code") == 429 or "throttled" in raw or "expected available in" in raw


def extract_throttle_seconds(res: dict) -> int:
    jitter = random.randint(2, 5)
    data = res.get("data")
    if isinstance(data, dict) and data.get("retry_after") is not None:
        try:
            return int(float(data["retry_after"])) + jitter
        except (ValueError, TypeError):
            pass
    raw_text = res.get("raw") or ""
    match = re.search(r"Expected available in\s+(\d+(?:\.\d+)?)\s+seconds?", raw_text, re.IGNORECASE)
    if match:
        return int(float(match.group(1))) + jitter
    return 30 + jitter


def sleep_with_countdown(total_seconds: int, reason: str = "محدودیت نرخ سرور") -> None:
    if remaining_run_seconds() <= total_seconds + 10:
        log_out(f"[STOP] زمان انتظار ({total_seconds}s) بیشتر از وقت باقی‌مانده است؛ خروج تمیز.")
        raise RunTimeLimitReached()

    resume_time = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=3, minutes=30, seconds=total_seconds)
    )
    log_out(f"[PAUSE] {reason} | مکث {total_seconds}s (ادامه {resume_time.strftime('%H:%M:%S')} IRST)")

    remaining = total_seconds
    while remaining > 0:
        step = min(60, remaining)
        safe_sleep(step)
        remaining -= step


def safe_api_call(session: MyDotSession, endpoint: str, method: str = "GET", body: dict = None) -> dict:
    while True:
        check_time_limit()
        res = session.call_api(endpoint, method, body)
        if is_throttled_response(res):
            wait_sec = extract_throttle_seconds(res)
            log_out(f"[THROTTLE] {(res.get('raw') or '').strip()}")
            sleep_with_countdown(wait_sec, reason="محدودیت نرخ سرور (429)")
            continue
        if res["code"] == 401:
            log_out("[AUTH] سشن منقضی شد؛ ورود مجدد...")
            if not session.ensure_login(force=True):
                raise RunTimeLimitReached()
            continue
        return res


def parse_iso_datetime(value):
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        m = re.search(r"\.(\d+)", s)
        if m:
            s = s[:m.start(1)] + (m.group(1) + "000000")[:6] + s[m.end(1):]
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def extract_post_datetime(post_obj: dict):
    if not isinstance(post_obj, dict):
        return None
    for key in ("created_at", "published_at", "updated_at", "timestamp", "date"):
        dt = parse_iso_datetime(post_obj.get(key))
        if dt is not None:
            return dt
    return None


def age_hours_from_dt(dt):
    if dt is None:
        return None
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (now_utc - dt).total_seconds() / 3600.0)


def check_user_active_recently(session: MyDotSession, uid: str, activity_cache: dict, known_post_dt=None) -> tuple:
    now_ts = time.time()
    post_age_h = age_hours_from_dt(known_post_dt)
    if post_age_h is not None and post_age_h <= ACTIVE_MAX_HOURS:
        activity_cache[uid] = (True, post_age_h, now_ts)
        return True, post_age_h

    cached = activity_cache.get(uid)
    if cached and (now_ts - cached[2]) < 7200:
        return cached[0], cached[1]

    res = safe_api_call(session, f"/dots/user/{uid}/?limit=3", "GET")
    if res["code"] != 200 or res["data"] is None:
        return False, None

    data = res["data"]
    rows = data.get("results") or [] if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not rows:
        activity_cache[uid] = (False, None, now_ts)
        return False, None

    latest_dt = None
    for row in rows:
        dt = extract_post_datetime(row)
        if dt is not None and (latest_dt is None or dt > latest_dt):
            latest_dt = dt

    if latest_dt is None:
        return False, None

    latest_age_h = age_hours_from_dt(latest_dt)
    is_active = (latest_age_h is not None) and (latest_age_h <= ACTIVE_MAX_HOURS)
    activity_cache[uid] = (is_active, latest_age_h, now_ts)
    return is_active, latest_age_h


# ======================= ۵. اسکنر اکسپلور (فقط پست‌های جدید و کاربران فعال) =======================

class ExploreScanner:
    def __init__(self, session: MyDotSession):
        self.session = session
        self.base_endpoints = [
            "/dots/media/trending/?limit=30",
            "/dots/trending/?limit=30",
            "/explore/?limit=30",
            "/dots/explore/?limit=30",
        ]
        self.next_urls = {ep: ep for ep in self.base_endpoints}
        self.disabled = set()
        self.idx = 0
        self.last_reset_mono = time.monotonic()

    def reset_to_newest(self) -> None:
        for ep in self.base_endpoints:
            self.next_urls[ep] = ep
        self.last_reset_mono = time.monotonic()

    def fetch_newest_batch(self) -> list:
        if (time.monotonic() - self.last_reset_mono) >= (EXPLORE_REFRESH_MINUTES * 60.0):
            log_out("[REFRESH] برگشت به صفحه اول اکسپلور برای پست‌ها و کاربران تازه‌فعال...")
            self.reset_to_newest()

        active_eps = [ep for ep in self.base_endpoints if ep not in self.disabled]
        if not active_eps:
            self.disabled.clear()
            active_eps = list(self.base_endpoints)

        my_names = {MY_USER.strip().lower(), self.session.active_username.strip().lower()}
        my_id = self.session.active_user_id

        for _ in range(len(active_eps)):
            base_ep = active_eps[self.idx % len(active_eps)]
            self.idx = (self.idx + 1) % len(active_eps)

            url = self.next_urls.get(base_ep) or base_ep
            res = safe_api_call(self.session, url, "GET")

            if res["code"] in (404, 405):
                if base_ep != "/dots/media/trending/?limit=30":
                    self.disabled.add(base_ep)
                continue

            if res["code"] != 200 or res["data"] is None:
                continue

            data = res["data"]
            if isinstance(data, dict):
                rows = data.get("results") or []
                nxt = data.get("next")
            elif isinstance(data, list):
                rows = data
                nxt = None
            else:
                rows = []
                nxt = None

            self.next_urls[base_ep] = nxt if nxt else base_ep

            posts = []
            seen_ids = set()

            for item in rows:
                if not isinstance(item, dict):
                    continue

                repost_obj = item.get("repost_of")
                if isinstance(repost_obj, dict):
                    target_dot_id = str(repost_obj.get("id") or "").strip()
                    target_item = repost_obj
                elif isinstance(repost_obj, str) and repost_obj.strip() and not repost_obj.strip().startswith("{"):
                    target_dot_id = repost_obj.strip()
                    target_item = item
                else:
                    target_dot_id = str(item.get("id") or "").strip()
                    target_item = item

                if not target_dot_id or target_dot_id.startswith("{") or target_dot_id in seen_ids:
                    continue
                if target_item.get("is_sensitive") or item.get("is_sensitive"):
                    continue

                author = (
                    target_item.get("author")
                    or target_item.get("user")
                    or item.get("author")
                    or item.get("user")
                    or {}
                )
                if not isinstance(author, dict):
                    author = {}

                author_id = str(author.get("id") or "").strip()
                author_uname = str(author.get("username") or "User").strip()

                if author_uname.lower() in my_names or (my_id and author_id == my_id):
                    continue

                vc = target_item.get("viewer_context") or item.get("viewer_context") or {}
                post_dt = extract_post_datetime(target_item) or extract_post_datetime(item)

                seen_ids.add(target_dot_id)
                posts.append({
                    "id": target_dot_id,
                    "author_id": author_id,
                    "author_username": author_uname,
                    "author_is_following": bool(author.get("is_following") or vc.get("is_following")),
                    "is_liked": bool(vc.get("is_liked")),
                    "created_dt": post_dt,
                })

            if posts:
                min_dt = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
                posts.sort(key=lambda p: p["created_dt"] or min_dt, reverse=True)
                log_out(f"[EXPLORE] دریافت {len(posts)} پست از {base_ep.split('?')[0]}")
                return posts

        return []


# ======================= ۶. بررسی فالو‌بک پس از چند روز و آنفالو =======================

def extract_user_obj(row: dict, list_type: str, my_id: str, my_username: str) -> dict:
    if not isinstance(row, dict):
        return {}
    keys = (
        ("following", "target", "user", "profile", "follower")
        if list_type == "following"
        else ("follower", "user", "profile", "target", "following")
    )
    my_low = (my_username or "").strip().lower()

    for key in keys:
        nested = row.get(key)
        if isinstance(nested, dict) and nested.get("id") and nested.get("username"):
            nid = str(nested["id"]).strip()
            nuname = str(nested["username"]).strip().lower()
            if (my_id and nid == my_id) or (my_low and nuname == my_low):
                continue
            return nested

    if row.get("id") and row.get("username"):
        rid = str(row["id"]).strip()
        runame = str(row["username"]).strip().lower()
        if not ((my_id and rid == my_id) or (my_low and runame == my_low)):
            return row
    return {}


def fetch_my_follower_ids(session: MyDotSession) -> set:
    my_username = session.active_username
    next_url = f"/auth/{my_username}/followers/?page_size=50"
    ids = set()

    while next_url:
        res = safe_api_call(session, next_url, "GET")
        if res["code"] != 200 or res["data"] is None:
            break
        data = res["data"]
        rows = data.get("results") or [] if isinstance(data, dict) else (data if isinstance(data, list) else [])
        next_url = data.get("next") if isinstance(data, dict) else None
        for row in rows:
            u = extract_user_obj(row, "followers", session.active_user_id, my_username)
            if u and u.get("id"):
                ids.add(str(u["id"]).strip())
        if next_url:
            safe_sleep(random.uniform(0.4, 0.9))

    return ids


def check_and_unfollow_expired(
    session: MyDotSession,
    followed_records: dict,
    unfollowed_set: set,
    state: dict,
) -> int:
    """
    کاربرانی که بیش از UNFOLLOW_AFTER_DAYS روز پیش فالو شده‌اند را چک می‌کند؛
    اگر پیج ما را فالو نکرده باشند، آنفالو می‌کند و از رکوردها حذف می‌کند.
    """
    now_ts = time.time()
    last_scan_ts = float(state.get("last_follower_scan_ts", 0.0))
    follower_ids = set(state.get("cached_follower_ids") or [])

    due_users = []
    cutoff_sec = UNFOLLOW_AFTER_DAYS * 86400.0
    for uid, rec in followed_records.items():
        if not isinstance(rec, dict):
            continue
        followed_at = float(rec.get("followed_at", 0.0))
        last_checked = float(rec.get("last_checked", 0.0))
        if (now_ts - followed_at) >= cutoff_sec and (now_ts - last_checked) >= 3600:
            due_users.append((followed_at, uid, str(rec.get("username") or "User")))

    if not due_users:
        return 0

    due_users.sort()  # قدیمی‌ترین فالوها اول چک شوند

    if not follower_ids or (now_ts - last_scan_ts) >= (UNFOLLOW_CHECK_INTERVAL_HOURS * 3600.0):
        log_out(f"[CHECK-FB] بروزرسانی لیست دنبال‌کنندگان @{session.active_username}...")
        follower_ids = fetch_my_follower_ids(session)
        state["cached_follower_ids"] = list(follower_ids)
        state["last_follower_scan_ts"] = now_ts
        save_json_dict(STATE_FILE, state)

    unfollowed_now = 0
    for followed_at, uid, uname in due_users[:15]:
        check_time_limit()
        days_passed = round((now_ts - followed_at) / 86400.0, 1)

        if uid in follower_ids:
            # فالو‌بک داده؛ تاریخ چک را آپدیت کن و نگه دار
            followed_records[uid]["last_checked"] = now_ts
            followed_records[uid]["follow_back"] = True
            save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
            continue

        log_out(f"[UNFOLLOW] @{uname} بعد از {days_passed} روز فالو‌بک نداده؛ در حال آنفالو...")
        res = safe_api_call(session, "/auth/unfollow/", "POST", {"target_id": uid})
        if res["code"] in (200, 201, 204):
            unfollowed_now += 1
            append_id(UNFOLLOWED_FILE, uid, unfollowed_set, label=f"@{uname}")
            followed_records.pop(uid, None)
            save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
            log_out(f"[OK] @{uname} آنفالو شد (بدون فالو‌بک پس از {days_passed} روز).")
            safe_sleep(random.uniform(MIN_DELAY, MAX_DELAY))
        elif res["code"] in (400, 403, 404):
            followed_records.pop(uid, None)
            save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
        else:
            followed_records[uid]["last_checked"] = now_ts
            save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
            safe_sleep(random.uniform(1.5, 3.0))

    return unfollowed_now


# ======================= ۷. حلقه اصلی =======================

def main() -> None:
    if not MY_USER or not MY_PASS:
        log_out("[ERR] متغیرهای MYDOT_USER و MYDOT_PASS را تنظیم کنید.")
        sys.exit(1)

    followed_records = load_json_dict(FOLLOWED_RECORDS_FILE)
    liked_set = load_id_set(LIKED_FILE)
    unfollowed_set = load_id_set(UNFOLLOWED_FILE)
    state = load_json_dict(STATE_FILE)

    session_follows = 0
    session_likes = 0
    session_unfollows = 0
    session_skipped = 0
    total_actions = 0

    actions_since_break = 0
    next_break_target = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)

    log_out(
        f"[START] ربات فعال مای‌دات | فالو/لایک فقط فعال‌ها و جدیدها (<= {int(ACTIVE_MAX_HOURS)}h) | "
        f"چک فالو‌بک و آنفالو بعد از {UNFOLLOW_AFTER_DAYS} روز"
    )

    wait_for_internet()
    session = MyDotSession(COOKIE_FILE)
    if not session.ensure_login():
        sys.exit(1)

    explore = ExploreScanner(session)
    activity_cache = {}

    like_queue = []
    follow_queue = []
    queued_like_ids = set()
    queued_follow_ids = set()
    cycle_idx = int(state.get("cycle_idx", 0))

    def refill_queues() -> int:
        batch = explore.fetch_newest_batch()
        added = 0
        for post in batch:
            pid = post["id"]
            p_age = age_hours_from_dt(post.get("created_dt"))
            is_fresh = (p_age is None) or (p_age <= POST_MAX_AGE_HOURS)

            if is_fresh and pid not in liked_set and not post["is_liked"] and pid not in queued_like_ids:
                like_queue.append(post)
                queued_like_ids.add(pid)
                added += 1

            aid = post["author_id"]
            if (
                aid
                and aid not in followed_records
                and not post.get("author_is_following")
                and aid not in queued_follow_ids
            ):
                follow_queue.append({
                    "id": aid,
                    "username": post["author_username"],
                    "created_dt": post["created_dt"],
                })
                queued_follow_ids.add(aid)
                added += 1

        return added

    try:
        while True:
            check_time_limit()
            if MAX_ACTIONS_PER_RUN > 0 and total_actions >= MAX_ACTIONS_PER_RUN:
                break

            current_action = ACTION_CYCLE[cycle_idx % len(ACTION_CYCLE)]
            action_succeeded = False

            # ۱. لایک پست‌های جدید کاربران فعال
            if current_action == "like":
                if not like_queue:
                    refill_queues()
                while like_queue:
                    check_time_limit()
                    post = like_queue.pop(0)
                    pid = post["id"]
                    if pid in liked_set:
                        continue
                    p_age = age_hours_from_dt(post.get("created_dt"))
                    if p_age is not None and p_age > POST_MAX_AGE_HOURS:
                        append_id(LIKED_FILE, pid, liked_set)
                        session_skipped += 1
                        continue
                    if post["author_id"]:
                        ok_act, _ = check_user_active_recently(
                            session, post["author_id"], activity_cache, known_post_dt=post.get("created_dt")
                        )
                        if not ok_act:
                            append_id(LIKED_FILE, pid, liked_set)
                            session_skipped += 1
                            continue
                    res = safe_api_call(session, f"/dots/{pid}/like/", "POST", {})
                    if res["code"] in (200, 201, 204):
                        append_id(LIKED_FILE, pid, liked_set)
                        session_likes += 1
                        action_succeeded = True
                        log_out(f"[LIKE] پست جدید @{post['author_username']} لایک شد.")
                        break
                    append_id(LIKED_FILE, pid, liked_set)
                    session_skipped += 1
                    safe_sleep(random.uniform(MIN_SKIP_DELAY, MAX_SKIP_DELAY))

            # ۲. فالو فقط کاربران فعال
            elif current_action == "follow":
                if not follow_queue:
                    refill_queues()
                while follow_queue:
                    check_time_limit()
                    u = follow_queue.pop(0)
                    uid = u["id"]
                    uname = u["username"]
                    if uid in followed_records:
                        continue
                    is_active, age_h = check_user_active_recently(
                        session, uid, activity_cache, known_post_dt=u.get("created_dt")
                    )
                    if not is_active:
                        session_skipped += 1
                        safe_sleep(random.uniform(MIN_SKIP_DELAY, MAX_SKIP_DELAY))
                        continue
                    if u.get("created_dt") is not None and random.random() < PROFILE_VIEW_CHANCE:
                        safe_api_call(session, f"/dots/user/{uid}/?limit=5", "GET")
                        safe_sleep(random.uniform(0.8, 2.0))

                    res = safe_api_call(session, "/auth/follow/", "POST", {"target_id": uid})
                    if res["code"] in (200, 201):
                        now_ts = time.time()
                        followed_records[uid] = {
                            "username": uname,
                            "followed_at": now_ts,
                            "last_checked": now_ts,
                            "follow_back": False,
                        }
                        save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
                        record_successful_follow()
                        session_follows += 1
                        action_succeeded = True
                        age_txt = f"{round(age_h, 1)}h" if age_h is not None else "new"
                        log_out(f"[FOLLOW] کاربر فعال @{uname} ({age_txt}) فالو شد.")
                        break
                    elif res["code"] in (400, 403):
                        session_skipped += 1
                        safe_sleep(random.uniform(MIN_SKIP_DELAY, MAX_SKIP_DELAY))
                    else:
                        safe_sleep(10)

            # ۳. بررسی فالو‌بک پس از چند روز و آنفالو
            elif current_action == "unfollow_check":
                unf = check_and_unfollow_expired(session, followed_records, unfollowed_set, state)
                if unf > 0:
                    session_unfollows += unf
                    action_succeeded = True

            cycle_idx = (cycle_idx + 1) % len(ACTION_CYCLE)
            state["cycle_idx"] = cycle_idx
            save_json_dict(STATE_FILE, state)

            if action_succeeded:
                total_actions += 1
                actions_since_break += 1
                log_out(
                    f"[STATS] لایک: {session_likes} | فالو: {session_follows} (۲۴س: {get_24h_count()}) | "
                    f"آنفالو بدون فالو‌بک: {session_unfollows}"
                )
                if actions_since_break >= next_break_target:
                    actions_since_break = 0
                    next_break_target = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)
                    br = round(random.uniform(BREAK_DURATION_MIN, BREAK_DURATION_MAX), 1)
                    log_out(f"[WAIT] استراحت طبیعی ({br}s)...")
                    safe_sleep(br)
                else:
                    safe_sleep(round(random.uniform(MIN_DELAY, MAX_DELAY), 1))
            else:
                safe_sleep(random.uniform(2.0, 4.0))

    except RunTimeLimitReached:
        log_out("[TIME] پایان نوبت با رسیدن به سقف زمان اجرا؛ وضعیت ذخیره شد.")
    except KeyboardInterrupt:
        log_out("[STOP] توقف دستی.")
    finally:
        save_json_dict(FOLLOWED_RECORDS_FILE, followed_records)
        state["cycle_idx"] = cycle_idx
        save_json_dict(STATE_FILE, state)
        log_out(
            f"[REPORT] لایک: {session_likes} | فالو فعال: {session_follows} (۲۴س: {get_24h_count()}) | "
            f"آنفالو بدون فالو‌بک: {session_unfollows} | ردشده: {session_skipped} | "
            f"در حال پیگیری: {len(followed_records)}"
        )


if __name__ == "__main__":
    main()
