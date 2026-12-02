#!/usr/bin/env python3
"""SUKISUKIトレカ API巡回スクリプト（ブラウザを使わない・トークンほぼ0）。
1アカウントあたり: サインイン→状態取得→ログインボーナス→完了済みミッション報酬受取
→Xシェア未完了ならシェアAPI（投稿なし）→デイリー等のミッション消化（いいね/フォロー/
シェア/トレード申請は申請→即取消、トレード募集は掲載→達成確認・受取→即取消で
募集を残さない。募集ミッションは生誕祭等の恒常グループも対象）→無料ガチャ→所持ガチャチケット全消費
（生誕祭パック156/157は専用チケットを持っている時だけチケットで引く。コインでは引かない）
→ギフトがあれば受け取る→コインが3000以上ある時だけ、かわこれ
（KAWAII LAB. COLLECTION、パック149）の10連（ボタン1492）のみを引く
（単発は引かない。3000未満なら何も引かない）→ミッション報酬・進捗ボーナス・ギフトの
未受取を0件まで受取→限定をコレクションに追加
→所持カードの記録・報告は限定カードのみ。限定のトレード・ユーザーの募集の変更・X投稿・149以外への
コイン使用はしない。
使い方: python3 sweep.py --only 1 [--dry-run] / python3 sweep.py --all [--dry-run]
パスワードは環境変数 SUKISUKI_PASSWORD か .password ファイル（権限600）から読む。
"""
import argparse, fcntl, json, os, re, sys, time
from datetime import datetime
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("SUKI_BASE", "https://kl-tc.sukisuki-shop.com/app").rstrip("/")
HEADERS = {"Content-Type": "application/json", "x-language": "2",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "X-Os": "macOS", "X-Os-Version-Id": "10.15.7", "X-Browser-Id": "Chrome 141.0.0.0",
    "Origin": "https://kl-tc.sukisuki-shop.com", "Referer": "https://kl-tc.sukisuki-shop.com/signin"}
# Cloudflare Workers 中継経由のときだけ共有鍵を付ける（2026-12-02）。
if os.environ.get("SUKI_RELAY_KEY"):
    HEADERS["X-Relay-Key"] = os.environ["SUKI_RELAY_KEY"]
PACE = float(os.environ.get("SUKI_PACE", "0.5"))
# サインイン全体ペーシング（2026-11-29）: 全プロセス横断でサインイン開始の
# 最小間隔を空ける。並列ワーカーを増やしてもサインインがバーストして
# 429 になるのを防ぐのが目的で、間隔は環境変数で調整できる。
SIGNIN_INTERVAL = float(os.environ.get("SUKI_SIGNIN_INTERVAL", "2.0"))
_SIGNIN_PACE_FILE = os.path.join(HERE, "work", "signin_pace.json")
_SIGNIN_LOCK_FILE = os.path.join(HERE, "work", "signin_pace.lock")


def _signin_slot():
    """次のサインイン開始時刻を予約し、その時刻まで待つ（全プロセス共通）。
    ペーシング用ファイルが壊れていてもサインイン自体は止めない。"""
    if SIGNIN_INTERVAL <= 0:
        return
    try:
        os.makedirs(os.path.dirname(_SIGNIN_PACE_FILE), exist_ok=True)
        with open(_SIGNIN_LOCK_FILE, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                try:
                    with open(_SIGNIN_PACE_FILE) as f:
                        last = float(json.load(f).get("last") or 0)
                except Exception:
                    last = 0.0
                slot = max(time.time(), last + SIGNIN_INTERVAL)
                tmp = _SIGNIN_PACE_FILE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump({"last": slot}, f)
                os.replace(tmp, _SIGNIN_PACE_FILE)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
        wait = slot - time.time()
        if wait > 0:
            time.sleep(wait)
    except Exception:
        pass
FREE_PACK, FREE_BUTTON = 5, "51"
COIN_PACK, COIN_BUTTON = 149, "1492"  # かわこれ（KAWAII LAB. COLLECTION）10連3000コイン（2026-12-01 ユーザー指示で 156単発から変更。単発ボタン1491は使わない）
COIN_MIN_BALANCE = 3000  # 残高（無償+有償）が3000未満ならコインでは何も引かない
COIN_GROUP_NAME = "CUTIE STREET"  # 10連のグループ選択（2026-12-01 ユーザー指示）

def coin_character_group_id(cli):
    """COIN_PACK の10連で選択するグループ（COIN_GROUP_NAME）の
    characterGroupId を API で名前から解決する。見つからなければ None。"""
    st, b = cli.get(f"/api/v1/characterGroups/cardPack/{COIN_PACK}")
    if st != 200 or not isinstance(b, dict):
        return None
    for g in b.get("characterGroups") or []:
        if g.get("characterGroupName") == COIN_GROUP_NAME:
            return g.get("characterGroupId")
    return None
TICKET_PACKS = (1, 3, 4)
# 生誕祭パックとその1回引きボタン。専用チケット（各生誕祭ミッショングループの
# 進捗ボーナス報酬）を持っている時だけチケットで引く。コインでは絶対に引かない
# （コイン消費先は COIN_PACK のみ、ユーザー指示 2026-11-19）。
# 156=梅田みゆ生誕祭（チケット item 155）/ 157=小川奈々子生誕祭（チケット item 157）
BIRTHDAY_TICKET_PACKS = ((156, "1561"), (157, "1571"))

# コイン消費保留（ユーザー指示 2026-11-16 19:18/19:19）:
# coin_hold.json がある間、対象範囲のアカウントはコイン消費を全面スキップする
# （チケット・無料ガチャ・ミッション消化は通常通り）。until（JST）を過ぎたら
# 自動で失効する。ウォッチドッグ再起動でも効くよう、判定はファイルベース。
COIN_HOLD_PATH = os.path.join(HERE, "coin_hold.json")
_hold_cache = {"mtime": None, "data": None}

def _coin_hold_data():
    try:
        mt = os.path.getmtime(COIN_HOLD_PATH)
    except OSError:
        return None
    if _hold_cache["mtime"] != mt:
        try:
            with open(COIN_HOLD_PATH) as f:
                _hold_cache["data"] = json.load(f)
        except Exception:
            _hold_cache["data"] = None
        _hold_cache["mtime"] = mt
    return _hold_cache["data"]

def coin_held(num):
    """アカウント番号 num がコイン消費保留の対象なら True。"""
    if num is None:
        return False
    try:
        n = int(num)
    except Exception:
        return False
    ranged = False
    data = _coin_hold_data()
    if data:
        expired = False
        until = data.get("until")
        if until:
            try:
                from datetime import timezone, timedelta
                if datetime.now(timezone(timedelta(hours=9))) >= datetime.fromisoformat(until):
                    expired = True
            except Exception:
                pass
        if not expired:
            ranged = any(lo <= n <= hi for lo, hi in (data.get("ranges") or []))
    if ranged:
        return True
    # 月末サイクル待機（work/month_end.json の standby）もコイン消費停止
    # （2026-11-27 ユーザー指示：月末リサイクル＋マンスリー消化後は待機）。
    try:
        me_path = os.path.join(HERE, "work", "month_end.json")
        mt2 = os.path.getmtime(me_path)
        if _hold_cache.get("me_mtime") != mt2:
            with open(me_path) as f:
                _hold_cache["me_standby"] = set(
                    int(x) for x in (json.load(f).get("standby") or []))
            _hold_cache["me_mtime"] = mt2
        if n in (_hold_cache.get("me_standby") or set()):
            return True
    except Exception:
        pass
    return False

def account_num_of(cli):
    """Client のメール（<番号>kawaii@catcat.uk）からアカウント番号を取り出す。"""
    m = re.match(r"(\d+)", getattr(cli, "email", "") or "")
    return int(m.group(1)) if m else None

def coin_held_cli(cli):
    return coin_held(account_num_of(cli))
RARITY = {20: "★2", 30: "★3", 40: "★4", 50: "★5"}
KAWAII_LAB = "KAWAII LAB. カードパック"

def get_password():
    pw = os.environ.get("SUKISUKI_PASSWORD")
    if pw:
        return pw
    p = os.path.join(HERE, ".password")
    if os.path.exists(p):
        with open(p) as f:
            return f.read().strip()
    return None

def find_cards(obj, out):
    if isinstance(obj, dict):
        if "cardId" in obj and "cardName" in obj:
            out.append({"cardId": str(obj["cardId"]), "name": obj.get("cardName"),
                "rarity": RARITY.get(obj.get("cardRarityType"), str(obj.get("cardRarityType"))),
                "rarityType": obj.get("cardRarityType"),
                "pack": obj.get("originalCardPackName") or obj.get("cardPackName"),
                "signed": obj.get("cardSignType") == 1})
        for v in obj.values():
            find_cards(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_cards(v, out)

# 限定判定はメンバー所属ベース（ユーザー指示 2026-11-15、2026-11-16に全箇所統一）:
# 限定 = パックが通常パック（KAWAII LAB. カードパック）以外 かつ カードのメンバー
# （デュオは構成メンバー）の所属グループが5グループのいずれか。
# KAWAII LAB. MATES／SOUTH など5グループ以外は、限定パックのカードでも通常扱い
# （パック名だけで判定すると TGC静岡等の MATES/SOUTH カードを限定と誤判定する）。
try:
    with open(os.path.join(HERE, "member_groups.json")) as _f:
        _MG = json.load(_f)
    MEMBER_GROUP = _MG.get("members") or {}
    LIMITED_GROUPS = tuple(_MG.get("limited_groups") or ())
except Exception:
    MEMBER_GROUP, LIMITED_GROUPS = {}, ()

def member_group_of(card):
    """カードの所属グループを member_groups.json（メンバー名／デュオ構成員）で判定する。
    5グループに属さなければ None（通常扱い）。名前で定まらなければ None
    （パック名フォールバックは誤判定防止のため 2026-11-25 ユーザー承認で削除）。
    main_transfer.member_group_of と同じ判定（正は member_groups.json）。"""
    name = card.get("cardName") or card.get("name") or ""
    if name in MEMBER_GROUP:
        g = MEMBER_GROUP[name]
        return g if g in LIMITED_GROUPS else None
    parts = [p.strip() for p in re.split(r"[✕×]", name)]
    if len(parts) > 1:
        gs = {MEMBER_GROUP[p] for p in parts if MEMBER_GROUP.get(p) in LIMITED_GROUPS}
        if len(gs) == 1:
            return gs.pop()
        if gs:
            return sorted(gs, key=LIMITED_GROUPS.index)[0]
    return None

def is_limited(card):
    """限定カード判定（メンバー所属ベース）。
    通常パック（KAWAII LAB. カードパック）のカードは所属にかかわらず通常。
    名前が無いカード（{"pack": ...} のみ等）は従来のパック判定にフォールバックする
    （保守的に限定として保護する。実運用の呼び出し箇所は全て名前付きで渡す）。"""
    pack = card.get("pack") or card.get("originalCardPackName") or card.get("cardPackName") or ""
    if not pack or pack == KAWAII_LAB:
        return False
    if not (card.get("cardName") or card.get("name")):
        return True
    return member_group_of(card) is not None

# --- 新規限定イベント記録（報告用チャットへの随時報告用、ユーザー指示 2026-11-16） ---
# ガチャで新規に引いた限定カードを results/<日付>/limited_events.jsonl へ追記する。
# 送信は limited_events.py（claim/confirm）と cron「sukisuki-limited-events-report」
# （30分間隔）が担い、二重送信は limited_events_state.json で防ぐ。
EVENTS_ROOT = os.path.join(HERE, "results")

def _jst_now():
    from datetime import timezone, timedelta
    return datetime.now(timezone(timedelta(hours=9)))

def game_day_str():
    """ゲーム日（JST 15:00 リセット基準）の日付文字列。

    巡回結果ファイルの保存先は暦日ではなくゲーム日で統一する
    （2026-11-23 恒久対策）。暦日基準だと、日跨ぎで稼働する再開
    セグメントが翌日フォルダへ書き込み、当日分の完了判定から
    見えなくなるうえ翌日分の done 判定を汚染する。
    """
    from datetime import timedelta
    return (_jst_now() - timedelta(hours=15)).strftime("%Y-%m-%d")

def account_num_from_email(email):
    m = re.match(r"^(\d+)kawaii@", email or "")
    return int(m.group(1)) if m else None

# --- 表示名の約束（ユーザー指示 2026-11-21、2026-11-22 改訂、2026-11-24 再改訂、
# 2026-11-28 「番号_ほしちゃむ」へ変更）
# サブアカウントの表示名は「番号_ほしちゃむ」に統一する（2026-11-21 に
# 「番号_しいたけ」化、それ以前は「番号」のみ。2026-11-22 に _しめじ へ
# 変更したが、2026-11-24 のユーザー指示で「番号_しいたけ」へ戻し、
# 2026-11-28 のユーザー指示で「番号_ほしちゃむ」へ変更）。
# 「69」を含む番号はサーバー側NGワードのため漢数字表記（tutorial.py の前例）。
# 本人確認では移行期間中どの形式でも自アカウントと判定できるよう、
# 判定は必ず name_matches_account() を通すこと（生文字列との直接比較は禁止）。
NAME_OVERRIDES = {69: "六十九", 169: "百六十九",
                  269: "二百六十九", 369: "三百六十九", 469: "四百六十九",
                  569: "五百六十九", 669: "六百六十九", 769: "七百六十九",
                  869: "八百六十九", 969: "九百六十九",
                  1069: "千六十九", 1169: "千百六十九",
                  1269: "千二百六十九", 1369: "千三百六十九", 1469: "千四百六十九",
                  1569: "千五百六十九", 1669: "千六百六十九",
                  1769: "千七百六十九", 1869: "千八百六十九", 1969: "千九百六十九"}
NAME_SUFFIX = "_ほしちゃむ"
PREV_SUFFIX = "_しいたけ"


def display_name(num):
    """現在の正: 新規設定・変更で使う表示名「番号_ほしちゃむ」。
    NG番号は漢数字＋サフィックス（例: 69 → 六十九_ほしちゃむ）。"""
    base = NAME_OVERRIDES.get(num)
    return f"{base}{NAME_SUFFIX}" if base else f"{num}{NAME_SUFFIX}"


def prev_display_name(num):
    """前形式の表示名（番号_しめじ。NG番号は漢数字）。"""
    base = NAME_OVERRIDES.get(num)
    return f"{base}{PREV_SUFFIX}" if base else f"{num}{PREV_SUFFIX}"


def legacy_display_name(num):
    """移行前の表示名（番号のみ。NG番号は漢数字）。"""
    return NAME_OVERRIDES.get(num, str(num))


def name_matches_account(name, num):
    """表示名 name がアカウント番号 num のものとして正しければ True。
    「番号のみ」「番号_しいたけ」「番号_しめじ」の全形式を自アカウントと
    判定する（移行互換のための本人確認ヘルパー）。"""
    if name is None or num is None:
        return False
    return str(name) in (legacy_display_name(num), prev_display_name(num),
                         display_name(num))

def record_limited_events(num, cards, source="draw"):
    """新規に引いた限定カード（is_limited 判定）を日次イベントファイルへ追記する。
    1回の呼び出しでは cardId ごとに1件として記録する（複数回引けばその分積み上がり、
    送信側で合算表示する）。記録に失敗しても呼び出し元の描画処理は止めない。"""
    try:
        if num is None:
            return
        picked = {}
        for c in cards or []:
            if is_limited(c):
                cid = str(c.get("cardId"))
                if cid not in picked:
                    picked[cid] = c
        if not picked:
            return
        import fcntl, uuid
        now = _jst_now()
        outdir = os.path.join(EVENTS_ROOT, game_day_str())
        os.makedirs(outdir, exist_ok=True)
        lines = []
        for cid, c in picked.items():
            lines.append(json.dumps({
                "id": uuid.uuid4().hex[:16],
                "ts": now.isoformat(timespec="seconds"),
                "account": num, "cardId": cid,
                "name": c.get("name"), "pack": c.get("pack"),
                "rarity": c.get("rarity"), "count": 1,
                "signed": bool(c.get("signed")), "source": source},
                ensure_ascii=False))
        with open(os.path.join(outdir, "limited_events.jsonl"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
            fcntl.flock(f, fcntl.LOCK_UN)
    except Exception:
        pass

# GET キャッシュ対象（読み取り専用で、状態変更は必ず POST を経由する
# エンドポイントだけ）。POST が1回でも走ったら全キャッシュを破棄する
# ため、古い状態を読むことはない（2026-11-27 高速化: 巡回1件で同じ
# ミッション状態・パック詳細・ギフト一覧を何度も取り直していた）。
_GET_CACHEABLE = ("/api/v1/missionGroups", "/api/v1/missions/",
                  "/api/v2/cardPacks/details",
                  "/api/v1/cardPacks/consumptionItems",
                  "/api/v1/cardPacks/",
                  "/api/v1/accounts/gifts",
                  "/api/v2/myCollectionGroups")


class Client:
    def __init__(self, email, password):
        self.email = email
        self.password = password
        self.s = requests.Session()
        self.home_status = None
        self._get_cache = {}

    def sign_in(self):
        self._get_cache.clear()
        _signin_slot()
        time.sleep(PACE)
        r = self.s.post(f"{BASE}/l/api/v1/auth/signIn", headers=HEADERS,
                        json={"email": self.email, "password": self.password}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"signIn {r.status_code} {r.text[:200]}")
        data = r.json()
        # 必須: ミッションの「ログインする」はサインインだけでは完了せず、
        # 直後の home POST（アプリ起動相当）で初めてカウントされる（2026-11-15 実証）。
        # req() の401再サインイン経路でも sign_in を経由するため、ここで送れば全経路をカバーする。
        # home の失敗でサインイン自体を失敗扱いにはしない（状態は home_status に残す）。
        time.sleep(PACE)
        try:
            hr = self.s.post(f"{BASE}/api/v1/userStatus/home", headers=HEADERS,
                             json={"appType": 1}, timeout=30)
            self.home_status = hr.status_code
        except requests.RequestException:
            self.home_status = None
        return data

    def req(self, method, path, _retry=True, **kw):
        # 429・5xx・一時的なネットワークエラーには bounded リトライ（最大3回、間隔を空ける）。
        # 401 は従来通り再サインインして1回だけ再試行する。
        # _max_retries（キーワード引数、APIには渡さない）: 5xx/ネットワーク
        # エラーのリトライ上限を呼び出し側で絞れる（既定3）。持続的な500に
        # 対する「確認だけ」の呼び出しは 10+20+30 秒の嵐で詰まるため、
        # 判定系（相手所持確認など）は小さい値を指定して速く失敗させる
        # （2026-11-24。失敗は呼び出し側が「不明」として区別する前提）。
        max_retries = kw.pop("_max_retries", 3)
        # GET キャッシュ（_GET_CACHEABLE のみ）。状態変更は POST 経由が
        # 前提で、POST の時点で全破棄する。401再サインインも sign_in で
        # 破棄される。
        _cache_key = None
        if method != "GET":
            self._get_cache.clear()
        elif any(path.startswith(p) for p in _GET_CACHEABLE):
            import copy as _copy
            _cache_key = (path, json.dumps(kw.get("params") or {},
                                           sort_keys=True, default=str))
            if _cache_key in self._get_cache:
                return _copy.deepcopy(self._get_cache[_cache_key])
        attempt = 0
        while True:
            time.sleep(PACE)
            fn = self.s.get if method == "GET" else self.s.post
            try:
                r = fn(f"{BASE}{path}", headers=HEADERS, timeout=30, **kw)
            except requests.RequestException:
                attempt += 1
                if attempt > 2 or attempt > max_retries:
                    raise
                time.sleep(5 * attempt)
                continue
            if r.status_code == 401 and _retry:
                self.sign_in()
                return self.req(method, path, _retry=False, **kw)
            if (r.status_code == 429 or r.status_code >= 500) and attempt < max_retries:
                attempt += 1
                time.sleep(10 * attempt)
                continue
            try:
                body = r.json()
            except ValueError:
                body = {"_raw": r.text[:200]}
            if _cache_key is not None and r.status_code == 200:
                import copy as _copy
                self._get_cache[_cache_key] = _copy.deepcopy(
                    (r.status_code, body))
            return r.status_code, body

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, payload=None, **kw):
        return self.req("POST", path, json=(payload if payload is not None else {}), **kw)

def owned_cards(cli):
    cards, page = [], 1
    while True:
        st, b = cli.get("/api/v1/collections", params={
            "sortKey": 1, "sortOrder": 0,
            "isLockedCardsOnly": False, "isOwnedCardsOnly": True,
            "page": page, "pageSize": 50})
        if st != 200:
            return None, f"collections {st} {str(b)[:150]}"
        if isinstance(b, dict) and isinstance(b.get("cards"), list):
            cards += b["cards"]
            pg = b.get("pagination") or {}
            if pg.get("hasNextPage"):
                # ページが前進しない応答で打ち切ると「部分的な所持」を
                # 完全な所持として誤認する。前進しない場合はエラーにする
                # （2026-11-24：失敗＝空／部分 との混同防止）。
                nxt = pg.get("currentPage", page) + 1
                if nxt <= page:
                    return None, (f"collections: pagination stalled "
                                  f"at page {page}")
                page = nxt
                if page > 100:
                    return None, "collections: page limit exceeded"
                continue
            return cards, None
        return None, f"collections: unexpected shape {str(b)[:150]}"

def receive_all_gifts(cli, log, dry_run=False):
    """未受取ギフトを全ページ走査して受け取る。
    公式UIの「まとめて受け取る」は表示ページ分（最大20件）しか送らないため、
    20件チャンクで送信し、チャンク失敗時は個別受取にフォールバックする
    （旧実装は全件一括POSTで、失敗すると丸ごと残っていた）。
    戻り値: (found, received, errors)"""
    ids, page, errors = [], 1, []
    while page <= 50:
        st, gb = cli.get("/api/v1/accounts/gifts",
                         params={"page": page, "pageSize": 50, "giftReceiveType": 1})
        if st != 200:
            errors.append(f"gifts list {st} {str(gb)[:120]}")
            break
        ids += [g.get("userGiftId") for g in ((gb or {}).get("gifts") or [])
                if g.get("userGiftId")]
        total = (((gb or {}).get("pagination") or {}).get("totalPages")) or 1
        if page >= total:
            break
        page += 1
    if not ids:
        return 0, 0, errors
    if dry_run:
        log.append(f"[dry] receive gifts x{len(ids)}")
        return len(ids), 0, errors
    received = 0
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        st, b = cli.post("/api/v1/accounts/gifts",
                         {"userGiftIds": [{"userGiftId": x} for x in chunk]})
        if st == 200:
            received += len(chunk)
            log.append(f"gifts receive x{len(chunk)} 200")
            continue
        log.append(f"gifts chunk x{len(chunk)} FAILED {st} {str(b)[:150]} -> individual fallback")
        for x in chunk:
            st2, b2 = cli.post("/api/v1/accounts/gifts",
                               {"userGiftIds": [{"userGiftId": x}]})
            if st2 == 200:
                received += 1
            else:
                errors.append(f"gifts receive single {x} {st2} {str(b2)[:150]}")
    return len(ids), received, errors

def add_gift_result(res, found, received):
    res["gifts_found"] = res.get("gifts_found", 0) + (found or 0)
    res["gifts_received"] = res.get("gifts_received", 0) + (received or 0)

def fetch_mission_state(cli, log=None):
    """全ミッショングループのミッション＋進捗ボーナスを取得する。
    取得に使うエンドポイントは sweep/finish_missions で実証済みのものだけ。"""
    st, mg = cli.get("/api/v1/missionGroups")
    if st != 200 or not isinstance(mg, dict):
        if log is not None:
            log.append(f"missionGroups fetch FAILED {st} {str(mg)[:120]}")
        return []
    groups = []
    for g in mg.get("missionGroups") or []:
        gid = str(g.get("missionGroupId"))
        st, b = cli.get(f"/api/v1/missions/{gid}")
        if st != 200 or not isinstance(b, dict):
            if log is not None:
                log.append(f"missions fetch gid={gid} FAILED {st} {str(b)[:120]}")
            continue
        groups.append({"gid": gid, "name": g.get("name") or b.get("name"),
                       "type": g.get("missionGroupType"),
                       "missions": b.get("missions") or [],
                       "bonuses": ((b.get("missionBonusProgress") or {}).get("bonuses") or [])})
    return groups

def is_target_mission_group(g):
    """ミッション消化パスの対象: デイリー（type=2）とウィークリー。"""
    name = g.get("name") or ""
    return g.get("type") == 2 or name == "デイリー" or "ウィークリー" in name

def unclaimed_from_state(state):
    missions, bonuses = [], []
    for g in state or []:
        for m in g.get("missions") or []:
            if m.get("isCompleted") and not m.get("isReceived") and not m.get("isLocked"):
                missions.append(f"{g.get('name')}:{m.get('name')}")
        for bn in g.get("bonuses") or []:
            if bn.get("isCompleted") and not bn.get("isReceived"):
                bonuses.append(f"{g.get('name')}:bonus{bn.get('missionBonusId')}")
    return {"missions": missions, "bonuses": bonuses}

def claim_from_state(cli, state, res, log, dry_run):
    """取得済み state に基づき、完了済みミッション報酬＋進捗ボーナスを受け取る。
    受取エンドポイントは finish_missions.claim_all と同じ実証済みのもの。"""
    claimed, failures = 0, []
    for g in state or []:
        gid = g.get("gid")
        for m in g.get("missions") or []:
            if not (m.get("isCompleted") and not m.get("isReceived") and not m.get("isLocked")):
                continue
            mid, nm = m.get("missionId"), m.get("name")
            if dry_run:
                log.append(f"[dry] claim mission {mid} {nm}")
                claimed += 1
                continue
            st, b = cli.post(f"/api/v1/missions/{mid}/reward", {})
            if st == 200:
                claimed += 1
                m["isReceived"] = True
                res.setdefault("rewards", []).append(f"{mid}:{nm} -> {str(b)[:200]}")
                log.append(f"claim mission {mid} {nm}: {st}")
            else:
                failures.append(f"mission {mid} {st} {str(b)[:120]}")
                log.append(f"claim mission {mid} FAILED {st} {str(b)[:120]}")
        for bn in g.get("bonuses") or []:
            if not (bn.get("isCompleted") and not bn.get("isReceived")):
                continue
            bid = bn.get("missionBonusId")
            if dry_run:
                log.append(f"[dry] claim bonus {bid} gid{gid}")
                claimed += 1
                continue
            st, b = cli.post(f"/api/v1/missions/{gid}/progress/rewards",
                             {"missionBonusId": bid})
            if st == 200:
                claimed += 1
                bn["isReceived"] = True
                amt = ((b or {}).get("reward") or {}).get("amount") or 0
                res.setdefault("rewards", []).append(f"bonus:{gid}:{bid} +{amt}")
                log.append(f"claim bonus {bid} gid{gid} +{amt}")
            else:
                failures.append(f"bonus {bid} gid{gid} {st} {str(b)[:120]}")
                log.append(f"claim bonus {bid} gid{gid} FAILED {st} {str(b)[:120]}")
    return {"claimed": claimed, "failures": failures}

def gift_count(cli):
    ids, page = [], 1
    while page <= 50:
        st, gb = cli.get("/api/v1/accounts/gifts",
                         params={"page": page, "pageSize": 50, "giftReceiveType": 1})
        if st != 200:
            return -1
        ids += [g.get("userGiftId") for g in ((gb or {}).get("gifts") or [])
                if g.get("userGiftId")]
        total = (((gb or {}).get("pagination") or {}).get("totalPages")) or 1
        if page >= total:
            break
        page += 1
    return len(ids)

def mission_reason(m):
    name = m.get("name") or ""
    if m.get("isLocked"):
        return "ロック中（対象外）"
    if "日間ログイン" in name or "明日もログイン" in name:
        return "ログイン日数待ち"
    if name == "ログインする":
        return "ログイン系（当日分は消化済み・日次リセット待ち）"
    if "トレード" in name and ("成功" in name or "成立" in name):
        return "トレード成功待ち（相手の承認待ち）"
    if "トレード" in name and "申請" in name:
        return "トレード申請（公開募集の条件待ち）"
    if "トレード" in name and "募集" in name:
        return "トレード募集（通常カード候補・掲載条件待ち）"
    if "★★★★★" in name:
        return "★5獲得（ガチャ運）"
    if "開封" in name or ("パック" in name and ("引" in name or "開" in name)):
        return "パック開封（当日分の描画条件なし）"
    if "獲得" in name and ("カード" in name or "枚" in name or "★" in name):
        return "カード獲得の累積・ガチャ依存"
    if "いいね" in name or "フォロー" in name or "シェア" in name:
        return "当日消化を試行済み（状態反映待ち・条件未達）"
    return "継続プレイで前進"

def claim_until_clean(cli, res, log, dry_run, state=None):
    """全カテゴリの報酬・進捗ボーナス・ギフトの未受取が0件になるまで受取を繰り返す（上限あり）。"""
    md = res.setdefault("mission_digest", {"target_groups": [], "actions": [], "claimed": 0})
    last_state = state
    for round_ in range(1 if dry_run else 4):
        if last_state is None:
            last_state = fetch_mission_state(cli, log)
        c = claim_from_state(cli, last_state, res, log, dry_run)
        md["claimed"] = md.get("claimed", 0) + c["claimed"]
        if c["failures"]:
            md.setdefault("claim_failures", []).extend(c["failures"])
        found, received, errs = receive_all_gifts(cli, log, dry_run)
        add_gift_result(res, found, received)
        res["errors"] += errs
        if dry_run:
            unc = unclaimed_from_state(last_state)
            return {"state": last_state, "unclaimed_missions": unc["missions"],
                    "unclaimed_bonuses": unc["bonuses"], "unclaimed_gifts": gift_count(cli)}
        verify = fetch_mission_state(cli, log)
        unc = unclaimed_from_state(verify)
        # receive_all_gifts がエラーなく全件処理できていれば、残ギフトは
        # found-received で確定する。再取得しない（リクエスト削減 2026-12-02）。
        gifts = (found - received) if not errs else gift_count(cli)
        last_state = verify
        if not unc["missions"] and not unc["bonuses"] and gifts == 0:
            return {"state": last_state, "unclaimed_missions": [], "unclaimed_bonuses": [],
                    "unclaimed_gifts": 0}
        if c["claimed"] == 0 and received == 0 and round_ >= 2:
            break
    unc = unclaimed_from_state(last_state)
    return {"state": last_state, "unclaimed_missions": unc["missions"],
            "unclaimed_bonuses": unc["bonuses"], "unclaimed_gifts": gift_count(cli)}

def find_listing_missions(state):
    """全グループから未達成の「トレード募集」系ミッションを集める。
    デイリー/ウィークリー以外の恒常グループ（生誕祭など）も対象に含める
    （例: 小川奈々子生誕祭グループの募集ミッション 89003）。
    申請系（名前に「申請」を含む）は do_applies 側の担当なので除外する。"""
    out = []
    for g in state or []:
        for m in g.get("missions") or []:
            name = m.get("name") or ""
            if m.get("isCompleted") or m.get("isLocked"):
                continue
            if "トレード" in name and "募集" in name and "申請" not in name:
                out.append((g, m))
    return out

def _cancel_one_listing(cli, pub, name, rec, log, dry_run):
    """公開募集を1件取り消す。取消し拒否（400 code 415050 = 掲載カードに
    未処理の申請あり）は失敗扱いにせず deferred として記録し、巡回全体は
    止めない（finish_missions.cleanup_my_listings と同じ作法）。"""
    if dry_run:
        log.append(f"[dry] cancel listing {pub} ({name})")
        rec["cancelled"].append(pub)
        return
    st, b = cli.post(f"/api/v1/trades/public/{pub}/cancel", {})
    code = b.get("code") if isinstance(b, dict) else None
    if st == 200:
        rec["cancelled"].append(pub)
        log.append(f"cancel listing {pub} ({name}) ok")
    elif st == 400 and (code == 415050 or "415050" in str(b)):
        rec["deferred"].append(pub)
        log.append(f"cancel listing {pub} ({name}) deferred "
                   f"(pending applications; cancellable after they are processed)")
    else:
        rec["failed"].append(pub)
        log.append(f"cancel listing {pub} ({name}) FAILED {st} {str(b)[:150]}")

def do_listing_mission(cli, res, log, dry_run, state=None):
    """募集ミッション消化（ユーザー指示 2026-11-19: 募集したらすぐ取り消す方式。
    同日17:26の明確化で厳密に条件付き: 未達成の募集ミッションが存在する
    アカウントでだけ実行し、無い・達成済みのアカウントでは募集に関する
    操作を一切しない。念のための掲載やルーチン化は禁止）。
    手順: まずミッション状態を確認し、対象ミッションがある場合に限り、
    1) 旧方式で残った運用募集（掲載・希望とも通常カード）を取り消し、
    2) 通常カードで公開募集を1件出し、達成を確認して報酬を受け取り、
       直後にその募集を取り消す（ここまで1セット）。
       進捗が targetCount に届くまでセットを繰り返す（1ミッション最大3セット）。
    限定カードは掲載・希望のどちらにも絶対に使わない。
    戻り値: 何か実施したら True。結果は res["listing_mission"] に記録する。"""
    import finish_missions as fm
    rec = res.setdefault("listing_mission",
                         {"created": [], "cancelled": [], "deferred": [],
                          "failed": [], "completed": []})
    acted = False
    # まずミッション状態を確認する。未達成の募集ミッションが無ければ、
    # 募集の作成・取消しを含め一切の募集操作をしない。
    # state が渡された場合はそれを再利用する（トークン削減 2026-11-20:
    # digest_missions が冒頭で取得した state は、その後のいいね/フォロー/
    # シェア/トレード申請アクションでは募集ミッションの未達成状態が
    # 変わらないため、募集対象の判定にそのまま使える）。
    if state is None:
        state = fetch_mission_state(cli, log)
    targets = find_listing_missions(state)
    if not targets:
        return acted
    # 募集ミッションがある場合だけ、既存の運用募集の残存を掃除する
    # （旧 sweep の do_listings 残存対策）
    try:
        existing = fm.all_my_listings(cli)
    except Exception as e:
        log.append(f"listing mission: my listings fetch FAILED {e!r}")
        existing = []
    for t in existing:
        if t.get("tradePublicStatusType") != 1 or not fm.is_operational_listing(t):
            continue
        _cancel_one_listing(cli, t.get("tradePublicId"),
                            (t.get("listingCard") or {}).get("cardName") or "",
                            rec, log, dry_run)
        acted = True
    # 募集ミッションの消化セット（全グループ対象）
    owned, oerr = owned_cards(cli)
    if owned is None:
        log.append(f"listing mission: owned_cards FAILED {oerr}")
        return acted
    normals = fm.normal_cards(owned)
    normals.sort(key=lambda c: (-(c.get("count") or 1), c.get("cardRarityType") or 99))
    if not normals:
        log.append("listing mission: no normal cards owned")
        return acted
    wish_pool = ["723"]  # finish_missions.do_listings と同じ実証済みの希望カード
    for g, m in targets:
        gid, mid, nm = g.get("gid"), m.get("missionId"), m.get("name")
        need = (m.get("targetCount") or 1) - (m.get("progressCount") or 0)
        log.append(f"listing mission target gid={gid} mid={mid} {nm} need={need}")
        for _set in range(max(0, min(need, 3))):
            before = fm.my_listings(cli)
            listed_ids = {str((t.get("listingCard") or {}).get("cardId"))
                          for t in before}
            # 掲載カードと希望カードが同一だとサーバーが 500 code 300002 で
            # 拒否する（2026-11-19 型Bの真因: 先頭候補が希望と同じ723になり、
            # 最初の失敗で break していたため28口座で募集が作れなかった。
            # 本日の作成失敗131件は全て create:723）。希望と同一のカードは
            # 候補から外し、作成に失敗しても break せず次の候補を試す
            cands = [c for c in normals
                     if str(c.get("cardId")) not in listed_ids
                     and str(c.get("cardId")) not in wish_pool]
            if not cands:
                cands = [c for c in normals
                         if str(c.get("cardId")) not in listed_ids]
            if not cands:
                log.append("listing mission: no unlisted normal card")
                break
            created_ok = False
            cur = None
            for cand in cands[:5]:
                cid = str(cand.get("cardId"))
                wish = wish_pool
                if cid in wish_pool:
                    alt = next((str(c.get("cardId")) for c in normals
                                if str(c.get("cardId")) != cid), None)
                    if alt is None:
                        continue
                    wish = [alt]
                if dry_run:
                    log.append(f"[dry] create listing card {cid} wish {wish} for {nm}")
                    rec["created"].append(cid)
                    acted = True
                    created_ok = True
                    break
                st, b = cli.post("/api/v1/trades/public",
                                 {"listingCardId": cid, "wishlistCardIds": wish})
                if st != 200:
                    log.append(f"listing create {cid} FAILED {st} {str(b)[:150]}")
                    rec["failed"].append(f"create:{cid}")
                    continue
                created_ok = True
                acted = True
                log.append(f"listing created card {cid} ({cand.get('cardName')}) "
                           f"wish {wish} for {nm}")
                before_ids = {str(t.get("tradePublicId")) for t in before}
                new_listings = [t for t in fm.my_listings(cli)
                                if str(t.get("tradePublicId")) not in before_ids]
                for t in new_listings:
                    rec["created"].append(t.get("tradePublicId"))
                # 達成確認 → 報酬受取 → 即取消し
                st, ms = cli.get(f"/api/v1/missions/{gid}")
                if st == 200 and isinstance(ms, dict):
                    cur = next((x for x in (ms.get("missions") or [])
                                if str(x.get("missionId")) == str(mid)), None)
                if cur is not None and cur.get("isCompleted"):
                    rec["completed"].append(f"{mid}:{nm}")
                    if not cur.get("isReceived") and not cur.get("isLocked"):
                        st2, b2 = cli.post(f"/api/v1/missions/{mid}/reward", {})
                        if st2 == 200:
                            res.setdefault("rewards", []).append(
                                f"{mid}:{nm} -> {str(b2)[:200]}")
                            log.append(f"claim {mid} {nm} (listing): {st2}")
                        else:
                            log.append(f"claim {mid} {nm} (listing) FAILED "
                                       f"{st2} {str(b2)[:120]}")
                for t in new_listings:
                    _cancel_one_listing(cli, t.get("tradePublicId"),
                                        (t.get("listingCard") or {}).get("cardName") or "",
                                        rec, log, dry_run)
                break
            if not created_ok:
                break
            if cur is not None and cur.get("isCompleted"):
                break
    return acted

def digest_missions(cli, res, log, dry_run, password, final=False, state=None):
    """デイリー/ウィークリーの未完了ミッションを、実証済み手順で能動的に進める。
    いいね/フォローは new_account、トレード申請/募集は finish_missions の関数を再利用する。
    XはシェアAPI呼び出しのみ（投稿しない）。限定カードはトレード対象にしない。
    state が渡された場合は fetch_mission_state を省略する（呼び出し側が
    取得済みの状態を引き継ぐ。リクエスト削減 2026-12-02）。"""
    md = res.setdefault("mission_digest", {"target_groups": [], "actions": [], "claimed": 0})
    if state is None:
        state = fetch_mission_state(cli, log)
    target = [g for g in state if is_target_mission_group(g)]
    md["target_groups"] = sorted({g.get("name") for g in target if g.get("name")})
    incomplete = [m for g in target for m in (g.get("missions") or [])
                  if not m.get("isCompleted") and not m.get("isLocked")]
    # フォロー判定だけは全グループを対象にする: 生誕祭等の恒常グループに
    # 未完了のフォローミッションがある場合も do_follow を発動させる
    # （型A2対策: 2026-11-19、175・294 の 89002 未達）。他のアクションの
    # 発動条件（対象グループのみ）は従来通り変えない
    incomplete_all = [m for g in state for m in (g.get("missions") or [])
                      if not m.get("isCompleted") and not m.get("isLocked")]
    actions = []
    like_ms = [m for m in incomplete if "いいね" in (m.get("name") or "")]
    if like_ms:
        need = max((m.get("targetCount") or 1) - (m.get("progressCount") or 0) for m in like_ms)
        need = max(1, min(need, 25))
        try:
            import new_account as na
            if na.do_like(cli, dry_run, log, max_likes=need):
                actions.append(f"like x{need}")
        except Exception as e:
            res["errors"].append(f"mission like FAILED {e!r}")
    if any("フォロー" in (m.get("name") or "") for m in incomplete_all):
        try:
            import new_account as na
            if na.do_follow(cli, password, dry_run, log):
                actions.append("follow")
        except Exception as e:
            res["errors"].append(f"mission follow FAILED {e!r}")
    if any((m.get("name") or "") == "Xにプロフィールをシェアする" for m in incomplete):
        if dry_run:
            log.append("[dry] socialShare (mission digest)")
            actions.append("share")
        else:
            st, b = cli.post("/api/v1/missions/socialShare",
                             {"platform": 1, "socialShareTargetType": 1})
            log.append(f"socialShare (mission digest) {st} {str(b)[:120]}")
            if st == 200:
                actions.append("share")
    trade_apply = any("トレード" in (m.get("name") or "") and "申請" in (m.get("name") or "")
                      for m in incomplete)
    if trade_apply:
        try:
            import finish_missions as fm
            st, prof = cli.get("/api/v1/accounts/profile")
            fm.do_applies(cli, (prof or {}).get("displayUserId"), log, dry_run)
            actions.append("trade_apply_cancel")
        except Exception as e:
            res["errors"].append(f"mission trade apply FAILED {e!r}")
    # 募集ミッション: デイリー/ウィークリーに限らず全グループが対象
    # （生誕祭等の恒常グループも含む）。「出して即取り消す」方式で消化し、
    # 募集は残さない（ユーザー指示 2026-11-19）
    try:
        if do_listing_mission(cli, res, log, dry_run, state=state):
            actions.append("trade_listing_cancel")
    except Exception as e:
        res["errors"].append(f"mission trade listing FAILED {e!r}")
    if final and any("開封" in (m.get("name") or "") or
                     ("パック" in (m.get("name") or "") and "引" in (m.get("name") or ""))
                     for m in incomplete):
        # supplement.py の実証手順: デイリー「パックを開封する」は無料パック描画で進める
        st, det = cli.get("/api/v2/cardPacks/details")
        for b in pack_buttons(det, FREE_PACK):
            if str(b.get("gachaButtonId")) == FREE_BUTTON and not b.get("isDisabled") \
                    and not b.get("isInsufficientConsumptionResourceCount"):
                res["draws"] += draw(cli, FREE_PACK, b, dry_run, log)
                actions.append("pack_open_free_draw")
                break
    md["actions"] = md.get("actions", []) + actions
    if actions:
        state = fetch_mission_state(cli, log)
    if final:
        cres = claim_until_clean(cli, res, log, dry_run, state=state)
        state = cres["state"] or state
        md["unclaimed_missions"] = cres["unclaimed_missions"]
        md["unclaimed_bonuses"] = cres["unclaimed_bonuses"]
        md["unclaimed_gifts"] = cres["unclaimed_gifts"]
        if cres["unclaimed_missions"] or cres["unclaimed_bonuses"] or cres["unclaimed_gifts"]:
            res["errors"].append(
                f"mission unclaimed left: missions={cres['unclaimed_missions']} "
                f"bonuses={cres['unclaimed_bonuses']} gifts={cres['unclaimed_gifts']}")
    else:
        c = claim_from_state(cli, state, res, log, dry_run)
        md["claimed"] = md.get("claimed", 0) + c["claimed"]
        if c["failures"]:
            md.setdefault("claim_failures", []).extend(c["failures"])
        found, received, errs = receive_all_gifts(cli, log, dry_run)
        add_gift_result(res, found, received)
        res["errors"] += errs
    remaining = []
    for g in state or []:
        if not is_target_mission_group(g):
            continue
        for m in g.get("missions") or []:
            if not m.get("isCompleted"):
                remaining.append({"group": g.get("name"), "name": m.get("name"),
                                  "progress": m.get("progressCount"),
                                  "target": m.get("targetCount"),
                                  "reason": mission_reason(m)})
    md["remaining"] = remaining
    return state

def pack_buttons(details, pack_id):
    for p in (details.get("cardPackDetails") or []):
        info = p.get("cardPackInfo") or {}
        if str(info.get("cardPackId")) == str(pack_id):
            groups = ((p.get("cardPackButtonInfo") or {}).get("gacha") or {}).get("gachaButtonGroups") or []
            return [g.get("gachaButton") or {} for g in groups]
    return []

def draw(cli, pack_id, button, dry_run, log, character_group_id=None):
    bid = button.get("gachaButtonId")
    # コイン消費保留の最終ガード: コイン消費ボタン（consumptionResourceType=3）は、
    # 保留対象アカウントではどの経路（巡回/完成版/残消費）から呼ばれても実行しない。
    if button.get("consumptionResourceType") == 3 and coin_held_cli(cli):
        log.append(f"coin draw held (pack {pack_id} btn {bid}) - skipped by coin_hold")
        return []
    body = {"consumptionResourceType": button.get("consumptionResourceType"),
            "consumptionResourceCount": button.get("consumptionResourceCount")}
    st, cons = cli.get(f"/api/v1/cardPacks/{pack_id}/gachaButtons/{bid}/consumptionItems")
    if st == 200 and isinstance(cons, dict):
        for k in ("ticketType", "ticketItemId", "characterGroupId"):
            if cons.get(k) is not None:
                body[k] = cons[k]
    if character_group_id is not None:
        # かわこれ10連のグループ選択（アプリの確認モーダルで選ぶもの）。
        # 選択グループのカードが★3以上3枚確定になる
        body["characterGroupId"] = str(character_group_id)
    if dry_run:
        log.append(f"[dry] draw pack {pack_id} btn {bid} body={body}")
        return []
    st, b = cli.post(f"/api/v2/cardPacks/{pack_id}/gachaButtons/{bid}", body)
    if st != 200:
        log.append(f"draw pack {pack_id} btn {bid} FAILED {st} {str(b)[:150]}")
        return []
    got = []
    find_cards(b, got)
    seen, uniq = set(), []
    for c in got:
        if c["cardId"] not in seen:
            seen.add(c["cardId"])
            uniq.append(c)
    log.append(f"draw pack {pack_id} btn {bid}: " +
               ", ".join(f"{c['name']}{c['rarity']}" + ("【限定】" if is_limited(c) else "") for c in uniq))
    record_limited_events(account_num_from_email(cli.email), uniq)
    return uniq

def draw_pack_with_ticket_only(cli, pack_id, button_id, log, dry_run):
    """生誕祭パックを、専用チケットを持っている時だけチケットで1回引く。
    戻り値: (引けたか, 獲得カードリスト)。
    チケットが無い場合は絶対に引かない（コインへのフォールバックはしない）。
    チケット所持の判定はボタンの consumptionItems（consumptionItemType==7）が正。"""
    st, cons = cli.get(f"/api/v1/cardPacks/{pack_id}/gachaButtons/{button_id}/consumptionItems")
    if st != 200 or not isinstance(cons, dict):
        return False, []
    if cons.get("consumptionItemType") != 7 or not cons.get("ticketItemId"):
        return False, []
    st, det = cli.get("/api/v2/cardPacks/details")
    btns = [b for b in pack_buttons(det, pack_id)
            if str(b.get("gachaButtonId")) == str(button_id)]
    if not btns or btns[0].get("isDisabled"):
        return False, []
    got = draw(cli, pack_id, btns[0], dry_run, log)
    return (bool(got) or dry_run), got

def draw_birthday_tickets_once(cli, log, dry_run):
    """専用チケットで引けるだけ引く（1パス分）。戻り値: (描画回数, 獲得)。
    2026-11-27 から対象は動的発見（spend_all_tickets）に一本化した。
    本関数は互換のため残す（中身は spend_all_tickets の1パス）。"""
    res_tmp = {"draws": []}
    n = spend_all_tickets(cli, res_tmp, log, dry_run, max_rounds=1)
    return n, res_tmp["draws"]


def all_pack_ids(details):
    ids = []
    for p in (details or {}).get("cardPackDetails") or []:
        pid = (p.get("cardPackInfo") or {}).get("cardPackId")
        if pid is not None:
            ids.append(pid)
    return ids


def _ticket_buttons(cli, det):
    """チケット払い（consumptionItemType==7）で今引けるボタンの一覧。
    (pack_id, button, ticketItemId) を返す。パック固定リストに頼らず
    全パックを走査するため、新パックのチケットも対象になる。
    終了パック（cardPackStatus!=2、例: 154 ASOBI EXPO は 2026-11-26
    終了で status=3）はボタンを表示しても描画APIが404で引けない
    （チケットは失効扱い）ため、対象から外す。"""
    out = []
    for p in (det or {}).get("cardPackDetails") or []:
        info = p.get("cardPackInfo") or {}
        if info.get("cardPackStatus") != 2:
            continue
        pid = info.get("cardPackId")
        if pid is None:
            continue
        for b in pack_buttons(det, pid):
            # details の insufficient は「どの支払い手段でも払えない」を
            # 意味する（チケット所持時も False になることを実測済み）
            if b.get("isDisabled") or \
                    b.get("isInsufficientConsumptionResourceCount"):
                continue
            if b.get("consumptionResourceType") == 7:
                # 汎用チケットボタン（パック1/3/4）は details だけで確定
                out.append((pid, b, None))
                continue
            # 生誕祭・イベント系は専用チケット所持時のみ consumptionItems
            # が type=7 を返すため、候補ボタンだけ実査する
            bid = b.get("gachaButtonId")
            st, cons = cli.get(
                f"/api/v1/cardPacks/{pid}/gachaButtons/{bid}/consumptionItems")
            if st != 200 or not isinstance(cons, dict):
                continue
            if cons.get("consumptionItemType") != 7:
                continue
            out.append((pid, b, cons.get("ticketItemId")))
    return out


def spend_all_tickets(cli, res, log, dry_run, max_rounds=50):
    """全パックのチケットを消費しきる（2026-11-27 再発防止の要）。
    汎用チケット（パック1/3/4）も専用チケット（生誕祭・EXPO等）も、
    チケット払いボタンを動的発見して進展がなくなるまで引く。
    コイン払いボタンは絶対に引かない。戻り値: 引けた回数。"""
    total = 0
    for _round in range(max_rounds):
        st, det = cli.get("/api/v2/cardPacks/details")
        if st != 200 or not isinstance(det, dict):
            break
        did = False
        for pid, b, _tid in _ticket_buttons(cli, det):
            before = len(res["draws"])
            res["draws"] += draw(cli, pid, b, dry_run, log)
            if len(res["draws"]) > before:
                did = True
                total += 1
        if dry_run or not did:
            break
    return total


def tickets_remaining(cli):
    """今チケットで引けるボタンが残っているか（検証用）。
    戻り値: [(pack_id, button_id, ticketItemId), ...]（空なら残なし）。"""
    st, det = cli.get("/api/v2/cardPacks/details")
    if st != 200 or not isinstance(det, dict):
        return []
    return [(pid, b.get("gachaButtonId"), tid)
            for pid, b, tid in _ticket_buttons(cli, det)]

def sweep_account(num, email, password, dry_run):
    res = {"account": num, "email": email, "dry_run": dry_run, "log": [],
           "draws": [], "rewards": [], "errors": []}
    log = res["log"]
    cli = Client(email, password)
    try:
        si = cli.sign_in()
    except Exception as e:
        res["errors"].append(f"LOGIN_FAILED {e}")
        return res
    log.append(f"signIn ok tutorialCompleted={si.get('isTutorialCompleted')}")
    st, lu = cli.get("/api/v1/accounts/loginUser")
    name = (lu or {}).get("userName")
    res["displayName"] = name
    if not name_matches_account(name, num):
        log.append(f"NOTE displayName={name} (expected {display_name(num)})")
    found, received, gerrs = receive_all_gifts(cli, log, dry_run)
    res["gifts_found"] = found
    res["gifts_received"] = received
    res["errors"] += gerrs
    st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
    coins = ((cons or {}).get("coin") or {})
    res["coins"] = {"free": coins.get("freeCoin"), "paid": coins.get("paidCoin"),
                    "packTicket": (cons or {}).get("packTicket")}
    log.append(f"coins free={res['coins']['free']} paid={res['coins']['paid']} packTicket={res['coins']['packTicket']}")
    # ミッション状態は fetch_mission_state で取得し、後段の digest_missions
    # （前半）へ引き継ぐ。従来は初期スキャンと digest で同じ取得を二重に
    # 行っていた（リクエスト削減 2026-12-02）。受取済みは state 側にも
    # マークし、digest 側の claim_from_state が二重受取しないようにする。
    state0 = fetch_mission_state(cli, log)
    claimable, share_mission = [], False
    for g in state0:
        gid = g.get("gid")
        for m in g.get("missions") or []:
            if m.get("isCompleted") and not m.get("isReceived") and not m.get("isLocked"):
                claimable.append((gid, m))
            if m.get("name") == "Xにプロフィールをシェアする" and not m.get("isCompleted"):
                share_mission = True
    res["missions_claimable"] = [f"{m.get('missionId')}:{m.get('name')}"
                                 for _, m in claimable]
    if not dry_run:
        st, b = cli.post("/api/v1/loginBonuses/receive", {})
        log.append(f"loginBonus {st} {str(b)[:150]}")
    else:
        log.append("[dry] loginBonus receive")
    for gid, m in claimable:
        mid, nm = m.get("missionId"), m.get("name")
        if dry_run:
            log.append(f"[dry] claim reward {mid} {nm}")
            res["rewards"].append(f"[dry]{mid}:{nm}")
            m["isReceived"] = True
            continue
        st, b = cli.post(f"/api/v1/missions/{mid}/reward", {})
        if st == 200:
            m["isReceived"] = True
            res["rewards"].append(f"{mid}:{nm} -> {str(b)[:200]}")
            log.append(f"claim {mid} {nm}: {st}")
        else:
            res["errors"].append(f"claim {mid} {st} {str(b)[:150]}")
    if share_mission:
        if dry_run:
            log.append("[dry] socialShare")
        else:
            st, b = cli.post("/api/v1/missions/socialShare",
                             {"platform": 1, "socialShareTargetType": 1})
            log.append(f"socialShare {st} {str(b)[:150]}")
            if st == 200:
                # シェアで完了したミッション報酬を同一run内で受け取る（従来は翌日回しだった）
                st, mg2 = cli.get("/api/v1/missionGroups")
                for g in (mg2 or {}).get("missionGroups") or []:
                    gid2 = g.get("missionGroupId")
                    st, ms2 = cli.get(f"/api/v1/missions/{gid2}")
                    for m in (ms2 or {}).get("missions") or []:
                        if m.get("name") == "Xにプロフィールをシェアする" \
                                and m.get("isCompleted") and not m.get("isReceived") \
                                and not m.get("isLocked"):
                            mid2 = m.get("missionId")
                            st, b = cli.post(f"/api/v1/missions/{mid2}/reward", {})
                            if st == 200:
                                res["rewards"].append(f"{mid2}:{m.get('name')} -> {str(b)[:200]}")
                                log.append(f"claim {mid2} {m.get('name')} (after share): {st}")
                            else:
                                res["errors"].append(f"claim share {mid2} {st} {str(b)[:150]}")
    # ミッション消化パス（前半）: デイリー等の未完了を能動的に進め、報酬・ボーナスを受け取る
    try:
        digest_missions(cli, res, log, dry_run, password, final=False,
                        state=state0)
    except Exception as e:
        res["errors"].append(f"mission digest(pre) FAILED {e!r}")
    st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
    coins = ((cons or {}).get("coin") or {})
    res["coins_after"] = {"free": coins.get("freeCoin"), "paid": coins.get("paidCoin"),
                          "packTicket": (cons or {}).get("packTicket")}
    st, det = cli.get("/api/v2/cardPacks/details")
    free_btn_state = "not_available"
    for b in pack_buttons(det, FREE_PACK):
        if str(b.get("gachaButtonId")) == FREE_BUTTON:
            if not b.get("isDisabled") \
                    and not b.get("isInsufficientConsumptionResourceCount"):
                free_btn_state = "available"
                res["draws"] += draw(cli, FREE_PACK, b, dry_run, log)
            else:
                # ボタンが消費済み（同ゲーム日に先行フロー/先行runが実施）
                free_btn_state = "already_used"
    res["_free_btn_state"] = free_btn_state
    # ガチャチケットは全て消費する（汎用・専用を問わず全パック動的発見。
    # 2026-11-27: 固定リスト方式では新パック（158 庄司なぎさ生誕祭）や
    # EXPO（154）のチケットが永久に残る事故があったため一本化）
    spend_all_tickets(cli, res, log, dry_run)
    # コイン消費（2026-12-01 ユーザー指示）: かわこれ（パック149）の
    # 10連（ボタン1492）のみ。単発は引かない。残高（無償+有償）3000未満
    # なら何も引かない。引く前に API でパック名を検証する。
    coin_pack_verified = None
    coin_group_id = None
    for _round in range(20):
        if coin_held(num):
            log.append("coin draws held (coin_hold) - skipped")
            break
        st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
        _coin = ((cons or {}).get("coin") or {})
        total_coin = (_coin.get("freeCoin") or 0) + (_coin.get("paidCoin") or 0)
        if total_coin < COIN_MIN_BALANCE:
            break
        if coin_pack_verified is None:
            stv, bp = cli.get(f"/api/v1/cardPacks/{COIN_PACK}")
            pname = ((bp or {}).get("cardPack") or {}).get("name") or ""
            coin_pack_verified = "KAWAII LAB. COLLECTION" in pname
            if not coin_pack_verified:
                log.append(f"coin pack {COIN_PACK} name mismatch ({pname}) - no coin draws")
            else:
                coin_group_id = coin_character_group_id(cli)
                if coin_group_id is None:
                    log.append(f"coin group {COIN_GROUP_NAME} not found - no coin draws")
        if not coin_pack_verified or coin_group_id is None:
            break
        st, det = cli.get("/api/v2/cardPacks/details")
        btns = [b for b in pack_buttons(det, COIN_PACK)
                if str(b.get("gachaButtonId")) == COIN_BUTTON]
        if not btns:
            log.append("kawakore pack 149 not listed (ended?) - no coin draws")
            break
        if btns[0].get("isDisabled") or btns[0].get("isInsufficientConsumptionResourceCount"):
            break
        res["draws"] += draw(cli, COIN_PACK, btns[0], dry_run, log,
                             character_group_id=coin_group_id)
    # ミッション消化パス（最終）: パック開封の取りこぼし確認＋全カテゴリの未受取を0件まで受取
    try:
        digest_missions(cli, res, log, dry_run, password, final=True)
    except Exception as e:
        res["errors"].append(f"mission digest(final) FAILED {e!r}")
    # 最終受取で進捗ボーナスの生誕祭チケットが新たに届いた場合、その run の
    # 描画フェーズは既に終わっているため、ここでチケット描画→受取をもう1周回す
    # （型A対策: 2026-11-19 に189件発生した「チケットを持ったまま描画機会を
    # 逃す」取りこぼしの再発防止）。描画はチケット所持時のみ・コインは使わない
    try:
        for _retry in range(3):
            drew_n = spend_all_tickets(cli, res, log, dry_run)
            if not drew_n:
                break
            got = []
            md = res.setdefault("mission_digest",
                                {"target_groups": [], "actions": [], "claimed": 0})
            md["actions"] = md.get("actions", []) + ["birthday_ticket_retry"]
            log.append(f"birthday ticket retry: drew {drew_n} after final digest")
            cres = claim_until_clean(cli, res, log, dry_run)
            md["unclaimed_missions"] = cres["unclaimed_missions"]
            md["unclaimed_bonuses"] = cres["unclaimed_bonuses"]
            md["unclaimed_gifts"] = cres["unclaimed_gifts"]
            if cres["unclaimed_missions"] or cres["unclaimed_bonuses"] \
                    or cres["unclaimed_gifts"]:
                res["errors"].append(
                    f"mission unclaimed left after birthday retry: "
                    f"missions={cres['unclaimed_missions']} "
                    f"bonuses={cres['unclaimed_bonuses']} "
                    f"gifts={cres['unclaimed_gifts']}")
            if dry_run:
                break
    except Exception as e:
        res["errors"].append(f"birthday ticket retry FAILED {e!r}")
    # 最終検証（2026-11-27 再発防止）: チケットが残っていたらもう一度
    # 消費を試み、それでも残る場合はエラーにして「完了」扱いにしない
    # （完了チェックが再巡回し、報告にも残る）。
    if not dry_run:
        try:
            _left = tickets_remaining(cli)
            if _left:
                spend_all_tickets(cli, res, log, dry_run)
                _left = tickets_remaining(cli)
            if _left:
                res["tickets_left"] = [
                    f"pack{p}/btn{b}/ticket{t}" for p, b, t in _left]
                res["errors"].append(
                    f"tickets left unspent: {res['tickets_left']}")
        except Exception as e:
            res["errors"].append(f"ticket final check FAILED {e!r}")
    st, groups = cli.get("/api/v2/myCollectionGroups")
    glist = (groups or {}).get("myCollectionGroups") or []
    # 表示名が番号と異なるアカウント（例: 69番は「69」がNGワードのため表示名「六十九」）にも対応
    cand_names = {str(num)}
    if name:
        cand_names.add(str(name))
    grp = next((g for g in glist if str(g.get("name")) in cand_names), None)
    if grp is None and not dry_run:
        created = False
        for cname in [str(num)] + ([str(name)] if name and str(name) != str(num) else []):
            st, b = cli.post("/api/v2/myCollectionGroups", {"name": cname, "tileSizeType": 6})
            if st in (200, 201):
                log.append(f"collection '{cname}' created")
                created = True
                break
            res["errors"].append(f"collection create '{cname}' {st} {str(b)[:150]}")
        if created:
            st, groups = cli.get("/api/v2/myCollectionGroups")
            glist = (groups or {}).get("myCollectionGroups") or []
            grp = next((g for g in glist if str(g.get("name")) in cand_names), None)
    owned, oerr = owned_cards(cli)
    if owned is None:
        res["errors"].append(f"owned_cards: {oerr}")
        owned = []
    inv = []
    for c in owned:
        pack = c.get("originalCardPackName") or c.get("cardPackName")
        if is_limited(c):
            _cnt = c.get("count") or c.get("ownedCardCount") or 1
            _res = c.get("reservedCount") or 0
            # snapshot と同じ意味論で reserved/free も記録する
            # （inventory_snapshot.build_inventory と同一。2026-11-27 追加:
            # 巡回が取った所持を snapshot の組立に再利用するため）
            _free = 0 if (c.get("isLocked") or c.get("isNotTradeable")) \
                else max(_cnt - _res, 0)
            inv.append({"cardId": str(c.get("cardId")), "name": c.get("cardName"),
                        "rarity": RARITY.get(c.get("cardRarityType"),
                                            str(c.get("cardRarityType"))),
                        "pack": pack, "count": _cnt,
                        "reserved": _res, "free": _free,
                        "limited": True})
    res["inventory_limited"] = inv
    if grp is not None:
        gid = grp["myCollectionGroupId"]
        st, cc = cli.get(f"/api/v2/myCollectionGroups/{gid}/cards", params={"page": 1, "pageSize": 1000})
        cards_in = (cc or {}).get("myCollectionCards") or []
        have = {str(x.get("cardId")) for x in cards_in if x.get("cardId")}
        used_seq = {x.get("tileSeq") for x in cards_in if x.get("tileSeq")}
        # tileSeqは15以降も使える（2026-11-14 実機確認・ユーザー指示）。上限なしで空き番号を払い出す
        free_seq = [s for s in range(1, len(used_seq) + len(inv) + 2) if s not in used_seq]
        missing = [c for c in inv if c["cardId"] not in have]
        res["collection"] = {"groupId": gid, "have": sorted(have),
                             "missing_limited": [c["cardId"] for c in missing]}
        ops = []
        if len(missing) > len(free_seq) and not dry_run:
            seen_tiles, dup_ops = {}, []
            for x in cards_in:
                cid = str(x.get("cardId"))
                if cid in seen_tiles:
                    dup_ops.append({"cardId": cid, "myCollectionCardSettingActionType": 2,
                                    "tileSeq": x.get("tileSeq")})
                else:
                    seen_tiles[cid] = x.get("tileSeq")
            if dup_ops:
                st2, b2 = cli.post(f"/api/v2/myCollectionGroups/{gid}/cards", {"operations": dup_ops})
                log.append(f"collection dedup {st2} removed {[o['cardId'] for o in dup_ops]}")
                if st2 == 200:
                    free_seq += sorted(o["tileSeq"] for o in dup_ops)
        for c, seq in zip(missing, free_seq):
            ops.append({"cardId": c["cardId"], "myCollectionCardSettingActionType": 1, "tileSeq": seq})
        if ops:
            if dry_run:
                log.append(f"[dry] add to collection {num}: {[o['cardId'] for o in ops]}")
            else:
                st, b = cli.post(f"/api/v2/myCollectionGroups/{gid}/cards", {"operations": ops})
                log.append(f"collection add {st} {str(b)[:150]}")
                if st != 200:
                    res["errors"].append(f"collection add {st} {str(b)[:150]}")
    st, tm = cli.get("/api/v1/trades/public/me", params={"pageSize": 10})
    res["open_listings"] = [f"{(t or {}).get('listingCard', {}).get('cardName')}"
                            f"{RARITY.get((t or {}).get('listingCard', {}).get('cardRarityType'), '')}"
                            for t in ((tm or {}).get("publicTrades") or [])]
    # 処理中に届いたギフト（ミッション報酬・キャンペーン配布等）の取りこぼし防止に末尾でも再確認する
    lfound, lreceived, lerrs = receive_all_gifts(cli, log, dry_run)
    if lfound:
        log.append(f"gifts late-check found={lfound} received={lreceived}")
        res["gifts_found"] = res.get("gifts_found", 0) + lfound
        res["gifts_received"] = res.get("gifts_received", 0) + lreceived
    res["errors"] += lerrs
    # 無料ガチャの実施証跡（2026-11-23 恒久対策）: 完了チェックが
    # 「無料ガチャ未実施ゼロ」を判定できるよう結果へ明示する。
    # drawn=このrunで引いた / already_used=同ゲーム日に実施済みでボタン消費済み
    # failed=描画を試みて失敗 / not_available=ボタン自体が無い / unknown=判定不能
    _fbs = res.pop("_free_btn_state", None)
    if any(l.startswith("draw pack 5 btn 51:") for l in log):
        res["free_gacha"] = "drawn"
    elif any("draw pack 5 btn 51 FAILED" in l for l in log):
        res["free_gacha"] = "failed"
    elif _fbs in ("already_used", "not_available"):
        res["free_gacha"] = _fbs
    else:
        res["free_gacha"] = "unknown"
    return res

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", type=int, default=None)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--from", dest="frm", type=int, default=None)
    ap.add_argument("--to", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-consolidate", action="store_true")
    ap.add_argument("--consolidate-max", type=int, default=10)
    args = ap.parse_args()
    with open(os.path.join(HERE, "accounts.json")) as f:
        accounts = json.load(f)
    if args.only is not None:
        nums = [args.only]
    elif args.all:
        nums = sorted(int(k) for k in accounts)
    elif args.frm is not None:
        nums = [n for n in sorted(int(k) for k in accounts)
                if n >= args.frm and (args.to is None or n <= args.to)]
    else:
        ap.error("specify --only N, --all, or --from N [--to M]")
    pw = get_password()
    if not pw:
        print("SUKISUKI_PASSWORD がありません（環境変数か .password ファイル）", file=sys.stderr)
        return 2
    day = game_day_str()
    outdir = os.path.join(HERE, "results", day)
    os.makedirs(outdir, exist_ok=True)
    summary = []
    for n in nums:
        email = accounts.get(str(n))
        if not email:
            print(f"[{n}] no email in accounts.json")
            continue
        print(f"[{n}] {email} {'(dry-run)' if args.dry_run else ''} ...", flush=True)
        try:
            res = sweep_account(n, email, pw, args.dry_run)
        except Exception as e:
            res = {"account": n, "email": email, "errors": [f"UNEXPECTED {e!r}"], "log": []}
        if args.dry_run:
            print(f"[{n}] (dry-run) result files not overwritten")
        elif "inventory_limited" in res:
            with open(os.path.join(outdir, f"acct-{n:02d}.json"), "w") as f:
                json.dump(res, f, ensure_ascii=False, indent=1)
        else:
            # 異常終了（ログイン失敗・予期せぬ例外）: 既存の acct-NN.json を
            # 所持情報なしで上書きしない（限定0枚に見える誤判定防止）。エラーは別名保存
            with open(os.path.join(outdir, f"acct-{n:02d}.error.json"), "w") as f:
                json.dump(res, f, ensure_ascii=False, indent=1)
            print(f"[{n}] ERROR result saved to acct-{n:02d}.error.json "
                  f"(existing acct file preserved)")
        d = res.get("draws") or []
        inv = res.get("inventory_limited") or []
        print(f"[{n}] done draws={len(d)} " +
              ", ".join(f"{c['name']}{c['rarity']}" for c in d) +
              f" | limited={len(inv)} gifts={res.get('gifts_received', 0)}" +
              f" coins={res.get('coins_after') or res.get('coins')}" +
              (f" | ERR: {'; '.join(res.get('errors') or [])}" if res.get("errors") else ""))
        summary.append({"account": n, "displayName": res.get("displayName"),
                        "draws": d, "inventory_limited": inv,
                        "gifts_received": res.get("gifts_received", 0),
                        "coins": res.get("coins_after") or res.get("coins"),
                        "rewards": res.get("rewards"), "errors": res.get("errors"),
                        "free_gacha": res.get("free_gacha"),
                        "mission_digest": res.get("mission_digest"),
                        "collection": res.get("collection"),
                        "open_listings": res.get("open_listings")})
    if not args.dry_run:
        # summary.json は自範囲だけで上書きしない（2026-11-23 恒久対策）。
        # 従来は --only/--from の各runが summary を自範囲だけに潰し、
        # sweep_check が「全員未実施」と誤判定して再開を最初から
        # やり直す病理の原因になっていた。既存分とマージして書く。
        import fcntl
        spath = os.path.join(outdir, "summary.json")
        with open(spath + ".lock", "w") as lockf:
            fcntl.flock(lockf, fcntl.LOCK_EX)
            merged = {}
            try:
                with open(spath) as f:
                    for e in json.load(f):
                        if isinstance(e, dict) and isinstance(e.get("account"), int):
                            merged[e["account"]] = e
            except Exception:
                pass
            for e in summary:
                merged[e["account"]] = e
            with open(spath, "w") as f:
                json.dump([merged[k] for k in sorted(merged)], f,
                          ensure_ascii=False, indent=1)
        print(f"saved to {outdir}")
    # 集約（consolidate_direct）と本垢集約（main_transfer）は巡回から切り離し、
    # 毎日12:00の単独ジョブ「sukisuki-consolidation-daily」で実行する
    # （ユーザー指示 2026-11-15）。巡回では実行しない。
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
