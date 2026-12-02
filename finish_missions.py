#!/usr/bin/env python3
"""復帰アカウント用・残ミッション消化（ユーザー指定手順、APIのみ）。
対象: チュートリアル/いいね/フォロー/報酬受取が済んだアカウントの残りを消化する。
  1) X連携: POST /api/v1/accounts/snsAccounts/1 {accountId: ランダム英数字}（platform 1=X）
  2) 全グループの完了済みミッション報酬＋進捗ボーナスを受取
     （マンスリー進捗ボーナス: 10件→1000コイン, 20件→1000コイン = 累計2000が目標）
  3) トレード申請: 他人の公開募集へ通常カードで申請→即取消を3回（申請ミッション）
  4) トレード募集: 通常カードを募集に出す（希望も通常カード）。
     実行中に他人から申請が来ていれば、双方通常カードの場合のみ承認する。
  7) 終了時清掃: 全ミッション消化と受取確認が終わった後、自分の公開募集のうち
     掲載・希望とも通常カードのもの（この運用で出したもの）を取り消す。
     掲載したままにするとカードが予約され続け「見えるのに出せない」状態が再発するため
     （2026-11-17 根本対策）。限定の掲載・希望に限定を含む掲載は対象外。
     掲載カードに未処理の申請が付いていてサーバーが取消しを拒否する場合
     （HTTP 400 code 415050）は失敗扱いにせず、申請処理後に取消し可能として記録する。
  5) 交換所: ファンチケットを交換（★4獲得ミッション未完了なら★4確定チケット1002を
     月上限まで優先、完了済みならLIVEチケット1003）。POST /exchangePlaces/categories/1 で状態取得、
     POST /exchangePlaces/exchangeItems/{id} で1回分交換。
  6) 描画ループ: チケット優先（パックチケット/LIVE/★4確定等）→コイン>=300で
     現在のコイン消費先パック（sweep.COIN_PACK）を引き、報酬受取と再描画を進展がなくなるまで繰り返す。
     コイン消費保留（coin_hold.json）の対象アカウントはコインを引かない。
禁止: 限定カードのトレード・X実投稿・対象外アカウントの操作。
使い方: python3 finish_missions.py --only 38 [--dry-run] / --accounts 38,39,40
結果は results/<当日>/finish-NN.json に保存。
"""
import argparse, json, os, random, string, subprocess, sys
from datetime import datetime
import sweep as sw
import new_account as na

HERE = os.path.dirname(os.path.abspath(__file__))
MONTHLY_GID = "46"
X_GID = "32"
TARGETS = [38, 39, 40, 41, 43, 44, 45]

def rand_x_name():
    chars = string.ascii_lowercase + string.digits
    return "".join(random.choices(chars, k=12))

def all_missions(cli):
    """{gid: {missions:[...], bonuses:[...]}} を返す"""
    out = {}
    st, mg = cli.get("/api/v1/missionGroups")
    for g in (mg or {}).get("missionGroups") or []:
        gid = str(g.get("missionGroupId"))
        st, b = cli.get(f"/api/v1/missions/{gid}")
        if st != 200 or not isinstance(b, dict):
            continue
        out[gid] = {"name": g.get("name"), "missions": b.get("missions") or [],
                    "bonuses": ((b.get("missionBonusProgress") or {}).get("bonuses") or [])}
    return out

def claim_all(cli, log, dry_run):
    """完了済みミッション報酬＋進捗ボーナスを全部受け取る。(受取件数, マンスリーボーナス受取額)"""
    data = all_missions(cli)
    n_claim, monthly_bonus = 0, 0
    for gid, d in data.items():
        for m in d["missions"]:
            if m.get("isCompleted") and not m.get("isReceived") and not m.get("isLocked"):
                if dry_run:
                    log.append(f"[dry] claim mission {m.get('missionId')} {m.get('name')}")
                    n_claim += 1
                    continue
                st, b = cli.post(f"/api/v1/missions/{m.get('missionId')}/reward", {})
                if st == 200:
                    n_claim += 1
                    log.append(f"claim mission {m.get('missionId')} {m.get('name')}")
                else:
                    log.append(f"claim mission {m.get('missionId')} FAILED {st} {str(b)[:120]}")
        for bn in d["bonuses"]:
            if bn.get("isCompleted") and not bn.get("isReceived"):
                if dry_run:
                    log.append(f"[dry] claim bonus {bn.get('missionBonusId')}")
                    n_claim += 1
                    continue
                st, b = cli.post(f"/api/v1/missions/{gid}/progress/rewards",
                                 {"missionBonusId": bn.get("missionBonusId")})
                if st == 200:
                    n_claim += 1
                    amt = ((b or {}).get("reward") or {}).get("amount") or 0
                    log.append(f"claim bonus {bn.get('missionBonusId')} gid{gid} +{amt}")
                    if gid == MONTHLY_GID:
                        monthly_bonus += amt
                else:
                    log.append(f"claim bonus {bn.get('missionBonusId')} FAILED {st} {str(b)[:120]}")
    return n_claim, monthly_bonus

def monthly_state(cli):
    st, b = cli.get(f"/api/v1/missions/{MONTHLY_GID}")
    ms = (b or {}).get("missions") or []
    done = [m for m in ms if m.get("isCompleted")]
    bonuses = ((b or {}).get("missionBonusProgress") or {}).get("bonuses") or []
    bonus_coins = sum((bn.get("reward") or {}).get("amount") or 0
                      for bn in bonuses if bn.get("isReceived"))
    return {"missions": ms, "completed": len(done), "bonus_coins_received": bonus_coins,
            "remaining": [m for m in ms if not m.get("isCompleted")]}

def mission_prog(cli, mid):
    st, b = cli.get(f"/api/v1/missions/{MONTHLY_GID}")
    for m in (b or {}).get("missions") or []:
        if str(m.get("missionId")) == str(mid):
            return m.get("progressCount") or 0, bool(m.get("isCompleted"))
    return 0, False

def normal_cards(owned):
    """通常カードだけを返す。限定・署名付きは除外。
    通常＝限定でないこと（限定判定はメンバー所属ベースの sw.is_limited。
    MATES/SOUTH 等の限定パック産カードも通常扱い、2026-11-16統一）"""
    out = []
    for c in owned or []:
        if not sw.is_limited(c) and not c.get("isNotTradeable") and c.get("cardSignType") != 1:
            out.append(c)
    return out

def my_listings(cli):
    st, b = cli.get("/api/v1/trades/public/me", params={"pageSize": 20})
    return (b or {}).get("publicTrades") or []

def all_my_listings(cli):
    """自分の公開募集を全ページ取得する（カーソルページング、scan2.py と同じ方式）"""
    out, cursor = [], None
    for _ in range(10):
        params = {"pageSize": 50}
        if cursor:
            params["cursor"] = cursor
        st, b = cli.get("/api/v1/trades/public/me", params=params)
        if st != 200:
            break
        out += (b or {}).get("publicTrades") or []
        cursor = ((b or {}).get("cursorPagination") or {}).get("nextCursor")
        if not cursor:
            break
    return out

def is_operational_listing(t):
    """この運用で出した掲載か: 掲載中（status 1）かつ掲載カード・希望カードが
    全て通常カード（限定でない）。限定の掲載／希望に限定を含む掲載は対象外。"""
    if t.get("tradePublicStatusType") != 1:
        return False
    if sw.is_limited(t.get("listingCard") or {}):
        return False
    return all(not sw.is_limited(w) for w in (t.get("wishlistCards") or []))

def cleanup_my_listings(cli, log, dry_run):
    """終了時清掃: 自分の公開募集のうち運用で出したもの（掲載・希望とも通常）を
    取り消し、掲載カードの予約を解放する。必ず全ミッション消化・受取確認の後に呼ぶこと
    （途中で消すとトレード成功ミッションが消化できなくなる）。
    取消し拒否（400 code 415050 = 掲載カードに未処理の申請あり）は失敗扱いにせず
    deferred（申請処理後に取消し可能）として記録する。"""
    result = {"cancelled": [], "deferred": [], "failed": [], "kept": 0}
    for t in all_my_listings(cli):
        if t.get("tradePublicStatusType") != 1:
            continue
        if not is_operational_listing(t):
            result["kept"] += 1
            continue
        pub = t.get("tradePublicId")
        name = (t.get("listingCard") or {}).get("cardName")
        if dry_run:
            log.append(f"[dry] cancel listing {pub} ({name})")
            result["cancelled"].append(pub)
            continue
        st, b = cli.post(f"/api/v1/trades/public/{pub}/cancel", {})
        code = b.get("code") if isinstance(b, dict) else None
        if st == 200:
            result["cancelled"].append(pub)
            log.append(f"cancel listing {pub} ({name}) ok")
        elif st == 400 and (code == 415050 or "415050" in str(b)):
            result["deferred"].append(pub)
            log.append(f"cancel listing {pub} ({name}) deferred "
                       f"(pending applications; cancellable after they are processed)")
        else:
            result["failed"].append(pub)
            log.append(f"cancel listing {pub} ({name}) FAILED {st} {str(b)[:150]}")
    log.append(f"listings cleanup: cancelled={len(result['cancelled'])} "
               f"deferred={len(result['deferred'])} failed={len(result['failed'])} "
               f"kept={result['kept']}")
    return result

def public_listings(cli, my_id, max_pages=10):
    out, cursor = [], None
    for _ in range(max_pages):
        params = {"pageSize": 20}
        if cursor:
            params["cursor"] = cursor
        st, b = cli.get("/api/v1/trades/public", params=params)
        if st != 200:
            break
        for t in (b or {}).get("publicTrades") or []:
            if t.get("displayUserId") != my_id:
                out.append(t)
        cursor = ((b or {}).get("cursorPagination") or {}).get("cursor")
        if not cursor:
            break
    return out

def do_x_link(cli, log, dry_run):
    st, prof = cli.get("/api/v1/accounts/profile")
    sns = (prof or {}).get("snsAccounts") or []
    cur = next((s.get("accountId") for s in sns if s.get("platform") == 1), None)
    if cur:
        log.append(f"x already registered: {cur}")
        return cur
    name = rand_x_name()
    if dry_run:
        log.append(f"[dry] x register {name}")
        return name
    st, b = cli.post("/api/v1/accounts/snsAccounts/1", {"accountId": name})
    log.append(f"x register {name}: {st} {str(b)[:120]}")
    if st == 200:
        return (b or {}).get("accountId") or name
    return None

def do_applies(cli, my_id, log, dry_run, need=3):
    """申請ミッション: 他人の募集に通常カードで申請→即取消。進捗が need に達したら終了"""
    prog, _ = mission_prog(cli, "46018")
    if prog >= need:
        log.append(f"apply mission already {prog}/{need}")
        return prog
    owned, _ = sw.owned_cards(cli)
    normals = normal_cards(owned)
    if not normals:
        log.append("apply: no normal cards owned")
        return prog
    # 提示候補: 所持枚数が多い順（取消で戻るが安全側に倒す）
    normals.sort(key=lambda c: -((c.get("count") or 1)))
    offer_ids = [str(c.get("cardId")) for c in normals]
    listed_ids = {str((t.get("listingCard") or {}).get("cardId")) for t in my_listings(cli)}
    offer_ids = [i for i in offer_ids if i not in listed_ids] or offer_ids
    listings = public_listings(cli, my_id)
    log.append(f"apply: scanning {len(listings)} listings, offer candidates {offer_ids}")
    tried = set()
    for t in listings:
        prog, _ = mission_prog(cli, "46018")
        if prog >= need:
            break
        pub = t.get("tradePublicId")
        if pub in tried:
            continue
        wish = [str(w.get("cardId")) for w in (t.get("wishlistCards") or [])]
        offer = next((i for i in offer_ids if i in wish), None)
        if not offer:
            continue
        tried.add(pub)
        if dry_run:
            log.append(f"[dry] apply to {pub} offer {offer}")
            prog += 1
            continue
        st, b = cli.post("/api/v1/trades",
                         {"tradeType": 2,
                          "targetCardId": str((t.get("listingCard") or {}).get("cardId")),
                          "targetDisplayUserId": t.get("displayUserId"),
                          "offerCardIds": [offer], "tradePublicId": pub})
        tid = (b or {}).get("tradeId") if isinstance(b, dict) else None
        if st != 200 or not tid:
            log.append(f"apply to {pub} FAILED {st} {str(b)[:150]}")
            continue
        st2, _ = cli.post(f"/api/v1/trades/{tid}/cancel", {})
        log.append(f"apply {pub} offer {offer} -> trade {tid}, cancel {st2}")
    prog, _ = mission_prog(cli, "46018")
    log.append(f"apply progress now {prog}/{need}")
    return prog

def do_listings(cli, log, dry_run, need=3):
    """募集ミッション: 通常カードを募集に出す（希望も通常カード）。
    掲載は run_one の終了時清掃（cleanup_my_listings）で取り消す"""
    prog, _ = mission_prog(cli, "46020")
    if prog >= need:
        log.append(f"listing mission already {prog}/{need}")
        return prog
    # 希望カード候補: 公開募集の wishlist にある通常カードIDを流用（なければ723）
    wish_pool = ["723"]
    owned, _ = sw.owned_cards(cli)
    normals = normal_cards(owned)
    normals.sort(key=lambda c: (-(c.get("count") or 1), c.get("cardRarityType") or 99))
    listed_ids = {str((t.get("listingCard") or {}).get("cardId")) for t in my_listings(cli)}
    cands = [c for c in normals if str(c.get("cardId")) not in listed_ids]
    for c in cands:
        prog, _ = mission_prog(cli, "46020")
        if prog >= need:
            break
        cid = str(c.get("cardId"))
        if dry_run:
            log.append(f"[dry] create listing card {cid} wish {wish_pool[0]}")
            prog += 1
            continue
        st, b = cli.post("/api/v1/trades/public",
                         {"listingCardId": cid, "wishlistCardIds": wish_pool})
        if st == 200:
            log.append(f"listing created card {cid} ({c.get('cardName')}) wish {wish_pool}")
        else:
            log.append(f"listing create {cid} FAILED {st} {str(b)[:150]}")
    prog, _ = mission_prog(cli, "46020")
    log.append(f"listing progress now {prog}/{need}")
    return prog

def draw_with_ticket_or_coin(cli, pack_id, button_id, log, dry_run):
    """パックチケットがあればチケットで、なければコインで1回引く。引けたら True"""
    st, cons = cli.get(f"/api/v1/cardPacks/{pack_id}/gachaButtons/{button_id}/consumptionItems")
    if st != 200 or not isinstance(cons, dict):
        return False
    if cons.get("consumptionItemType") == 7 and cons.get("ticketItemId"):
        body = {"consumptionResourceType": 7, "consumptionResourceCount": 1,
                "ticketType": cons.get("ticketType"), "ticketItemId": cons.get("ticketItemId")}
        if dry_run:
            log.append(f"[dry] ticket draw pack {pack_id} ticket {cons.get('ticketItemId')}")
            return True
        st, b = cli.post(f"/api/v2/cardPacks/{pack_id}/gachaButtons/{button_id}", body)
        if st != 200:
            log.append(f"ticket draw pack {pack_id} FAILED {st} {str(b)[:150]}")
            return False
        got = []
        sw.find_cards(b, got)
        log.append(f"ticket draw pack {pack_id}: " +
                   ", ".join(f"{c['name']}{c['rarity']}" for c in got[:3]))
        sw.record_limited_events(sw.account_num_from_email(cli.email), got,
                                 source="fm-ticket")
        return True
    # コイン描画は sweep の draw に委譲（ボタン情報が必要）
    st, det = cli.get("/api/v2/cardPacks/details")
    btns = [b for b in sw.pack_buttons(det, pack_id) if str(b.get("gachaButtonId")) == str(button_id)]
    if not btns or btns[0].get("isDisabled") or btns[0].get("isInsufficientConsumptionResourceCount"):
        return False
    gid = None
    if pack_id == sw.COIN_PACK:
        # かわこれ10連はグループ選択（CUTIE STREET）が必須
        gid = sw.coin_character_group_id(cli)
        if gid is None:
            log.append(f"coin group {sw.COIN_GROUP_NAME} not found - no coin draw")
            return False
    got = sw.draw(cli, pack_id, btns[0], dry_run, log, character_group_id=gid)
    return bool(got) or dry_run

EX_STAR4 = "1002"  # (毎月)★4確定チケット: ファンチケット15枚/回, 月2回まで
EX_LIVE = "1003"   # (毎月)LIVEチケット: ファンチケット5枚/回, 月5回まで

def star4_done(cli):
    ms = monthly_state(cli)
    for m in ms["missions"]:
        if "★★★★" in (m.get("name") or ""):
            return bool(m.get("isCompleted"))
    return False

def exchange_state(cli):
    st, b = cli.post("/api/v1/exchangePlaces/categories/1", {})
    if st != 200 or not isinstance(b, dict):
        return None
    fan = 0
    for ci in b.get("consumptionItems") or []:
        if str(ci.get("itemId")) == "8":
            fan = ci.get("userOwnedCount") or 0
    items = {str(it.get("id")): it for it in b.get("exchangeItems") or []}
    return {"fan": fan, "items": items}

def do_exchange(cli, log, dry_run):
    """ファンチケット交換: ★4獲得ミッション未完了なら★4確定(1002)を月上限まで優先。
    ★4獲得済みならLIVE(1003)。返り値は交換したアイテムIDのリスト"""
    exchanged = []
    want4 = not star4_done(cli)
    for _ in range(6):
        ex = exchange_state(cli)
        if not ex:
            log.append("exchange: state fetch failed")
            break
        fan = ex["fan"]
        target = ex["items"].get(EX_STAR4 if want4 else EX_LIVE)
        if not target:
            log.append(f"exchange: target item missing (want4={want4})")
            break
        cost = (target.get("consumptionItem") or {}).get("count") or 0
        left = (target.get("maxExchangeCount") or 0) - (target.get("exchangeCount") or 0)
        if left <= 0 or fan < cost or not target.get("canExchange"):
            log.append(f"exchange stop: fan={fan} item={target.get('id')} "
                       f"left={left} cost={cost} can={target.get('canExchange')}")
            break
        iid = str(target.get("id"))
        if dry_run:
            log.append(f"[dry] exchange {iid} ({target.get('name')}) cost {cost} fan={fan}")
            exchanged.append(iid)
            break
        st, b = cli.post(f"/api/v1/exchangePlaces/exchangeItems/{iid}", {})
        if st != 200:
            log.append(f"exchange {iid} FAILED {st} {str(b)[:150]}")
            break
        log.append(f"exchange {iid} ({target.get('name')}) ok, fan {fan}->{fan - cost}")
        exchanged.append(iid)
    return exchanged

def receive_gifts(cli, log):
    """未受取ギフトを全部受け取る（交換所の報酬チケットもギフトで届く）。
    全ページ走査し（旧実装は page 1 のみで51件以上を取りこぼした）、
    公式UIに合わせて20件チャンク＋失敗時は個別受取にフォールバックする。"""
    gids, page = [], 1
    while page <= 50:
        st, gb = cli.get("/api/v1/accounts/gifts",
                         params={"page": page, "pageSize": 50, "giftReceiveType": 1})
        if st != 200:
            log.append(f"gifts list FAILED {st} {str(gb)[:120]}")
            break
        gids += [g.get("userGiftId") for g in ((gb or {}).get("gifts") or [])
                 if g.get("userGiftId")]
        total = (((gb or {}).get("pagination") or {}).get("totalPages")) or 1
        if page >= total:
            break
        page += 1
    if not gids:
        return 0
    received = 0
    for i in range(0, len(gids), 20):
        chunk = gids[i:i + 20]
        st, b = cli.post("/api/v1/accounts/gifts",
                         {"userGiftIds": [{"userGiftId": x} for x in chunk]})
        if st == 200:
            received += len(chunk)
            continue
        log.append(f"gifts chunk x{len(chunk)} FAILED {st} {str(b)[:120]} -> individual fallback")
        for x in chunk:
            st2, _b2 = cli.post("/api/v1/accounts/gifts",
                                {"userGiftIds": [{"userGiftId": x}]})
            if st2 == 200:
                received += 1
    log.append(f"gifts receive x{received}/{len(gids)}")
    return received

def do_draws_loop(cli, log, dry_run, max_rounds=24):
    total_draws = 0
    all_exchanged = []
    for rnd in range(max_rounds):
        claim_all(cli, log, dry_run)
        ms = monthly_state(cli)
        if ms["completed"] >= 20:
            log.append(f"monthly 20 reached at round {rnd}")
            break
        all_exchanged += do_exchange(cli, log, dry_run)
        if not dry_run:
            receive_gifts(cli, log)  # 交換報酬チケットを受け取ってから描画する
        drew = False
        # チケット系パック (1=LIVE, 3=★4確定, 4=★5確定) のボタン
        st, det = cli.get("/api/v2/cardPacks/details")
        for pid in sw.TICKET_PACKS:
            for b in sw.pack_buttons(det, pid):
                if b.get("consumptionResourceType") == 7 and not b.get("isDisabled") \
                        and not b.get("isInsufficientConsumptionResourceCount"):
                    got = sw.draw(cli, pid, b, dry_run, log)
                    if got or dry_run:
                        drew = True
                        total_draws += 1
        # EXPO パックのチケット描画（コインは使わない）(153=CS, 154=FZ: チケットのみ)
        for pid, bid in ((153, "1531"), (154, "1541")):
            guard = 0
            while True:
                guard += 1
                if guard > 100:  # 安全上限（暴走防止）
                    log.append(f"draw loop guard hit pack {pid}")
                    break
                st, cons = cli.get(f"/api/v1/cardPacks/{pid}/gachaButtons/{bid}/consumptionItems")
                if st == 200 and isinstance(cons, dict) and cons.get("consumptionItemType") == 7:
                    if draw_with_ticket_or_coin(cli, pid, bid, log, dry_run):
                        drew = True
                        total_draws += 1
                        if dry_run:
                            # dry-runでは消費状態が変わらないため1回で抜ける（無限ループ防止）
                            break
                        continue
                break
        # 生誕祭パックのチケット描画（コインは使わない）: 専用チケット（進捗ボーナス
        # 報酬）を持っている時だけチケットで引く。156=梅田みゆ / 157=小川奈々子。
        # 特に157は「パックを1回引こう」ミッション達成に必須（ユーザー指示 2026-11-19:
        # 小川奈々子生誕パックはガチャチケット消費可、コインは梅田みゆ生誕のみ）
        for pid, bid in sw.BIRTHDAY_TICKET_PACKS:
            guard = 0
            while True:
                guard += 1
                if guard > 20:  # チケットは最大でも数枚。安全上限（暴走防止）
                    log.append(f"draw loop guard hit pack {pid}")
                    break
                drew_t, _got = sw.draw_pack_with_ticket_only(cli, pid, bid, log, dry_run)
                if not drew_t:
                    break
                drew = True
                total_draws += 1
                if dry_run:
                    break
        # コインは現在の消費先パック（sweep.COIN_PACK）の10連のみ
        # （2026-12-01 ユーザー指示: かわこれ149/ボタン1492、残高3000未満は
        # 引かない、単発なし）。保留対象アカウントは引かない
        st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
        _coin = ((cons or {}).get("coin") or {})
        free = (_coin.get("freeCoin") or 0) + (_coin.get("paidCoin") or 0)
        if free >= sw.COIN_MIN_BALANCE and sw.coin_held_cli(cli):
            log.append("coin draws held (coin_hold) - skipped")
        while free >= sw.COIN_MIN_BALANCE and not sw.coin_held_cli(cli):
            if not draw_with_ticket_or_coin(cli, sw.COIN_PACK, sw.COIN_BUTTON, log, dry_run):
                break
            drew = True
            total_draws += 1
            st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
            _coin = ((cons or {}).get("coin") or {})
            free = (_coin.get("freeCoin") or 0) + (_coin.get("paidCoin") or 0)
            if dry_run:
                break
        if not drew:
            log.append(f"draw loop stop round {rnd}: no draws possible")
            break
    return total_draws, all_exchanged

def check_incoming(cli, log, dry_run):
    """自分の募集への申請を確認し、双方通常カードなら承認する。
    提示カードは trade.offerCards から明示的に特定する（応答全体の走査順に依存しない）。
    tradePublicId が判明する申請は、自分の募集一覧（my_open）に含まれるものだけを対象にする。"""
    accepted = 0
    st, b = cli.get("/api/v1/activities", params={"page": 1, "pageSize": 50})
    acts = (b or {}).get("activities") or []
    trade_acts = [a for a in acts if a.get("activityType") == 301]
    log.append(f"incoming check: activities={len(acts)} trade-type={len(trade_acts)}")
    my_open = {str(t.get("tradePublicId")) for t in my_listings(cli)}
    for a in trade_acts:
        d = a.get("activityDetail") or {}
        tid = d.get("tradeId") or a.get("tradeId")
        if not tid:
            continue
        st, tb = cli.get(f"/api/v1/trades/{tid}")
        if st != 200 or not isinstance(tb, dict):
            continue
        trade = tb.get("trade") or tb
        if trade.get("tradeStatusType") != 1:
            continue
        # 自分の募集への申請かどうか（tradePublicId が分かる場合は my_open と照合）
        pub = trade.get("tradePublicId")
        if pub is not None and str(pub) not in my_open:
            log.append(f"incoming trade {tid} skipped (not my listing: {pub})")
            continue
        # 双方のカードが通常（限定でない）であることを targetCard / offerCards で確認
        # （限定判定はメンバー所属ベース。MATES/SOUTH の限定パック産も通常扱い）
        target = trade.get("targetCard") or {}
        offers = trade.get("offerCards") or []
        if not offers:
            log.append(f"incoming trade {tid} skipped (no offerCards)")
            continue
        packs = {(target.get("cardPackName") or "")} | \
                {(o.get("cardPackName") or "") for o in offers}
        if not sw.is_limited(target) and all(not sw.is_limited(o) for o in offers):
            # 提示カードは offerCards の先頭を明示的に使う（対象カード側を誤選択しない）
            offer = str(offers[0].get("cardId"))
            if dry_run:
                log.append(f"[dry] accept incoming trade {tid} offer {offer}")
                accepted += 1
                continue
            st2, b2 = cli.post(f"/api/v1/trades/{tid}/accept",
                               {"selectedOfferCardId": offer})
            log.append(f"accept incoming trade {tid} offer {offer}: {st2} {str(b2)[:120]}")
            if st2 == 200:
                accepted += 1
        else:
            log.append(f"incoming trade {tid} skipped (packs={packs})")
    return accepted

def run_one(num, email, password, dry_run):
    log, errors = [], []
    res = {"account": num, "log": log, "errors": errors}
    cli = sw.Client(email, password)
    try:
        cli.sign_in()
    except Exception as e:
        errors.append(f"LOGIN_FAILED {e}")
        return res
    st, prof = cli.get("/api/v1/accounts/profile")
    my_id = (prof or {}).get("displayUserId")
    res["displayUserId"] = my_id
    # ログインボーナス＆ギフト（コイン/カードの取りこぼし防止）
    if not dry_run:
        st, b = cli.post("/api/v1/loginBonuses/receive", {})
        log.append(f"loginBonus {st}")
        receive_gifts(cli, log)
    # 1) X連携
    res["x_account"] = do_x_link(cli, log, dry_run)
    # 2) 報酬・ボーナス受取
    claim_all(cli, log, dry_run)
    # 3) トレード申請×3
    res["apply_progress"] = do_applies(cli, my_id, log, dry_run)
    # 4) トレード募集×3（掲載したまま）
    res["listing_progress"] = do_listings(cli, log, dry_run)
    # 5) 描画ループ（交換所でファンチケット→チケット交換→チケット描画→コイン10連（かわこれ149）、報酬受取を挟む）
    res["draws"], res["exchanged_tickets"] = do_draws_loop(cli, log, dry_run)
    # 申請・募集がまだ不足なら、カードが増えた今の状態でもう一度
    prog, _ = mission_prog(cli, "46018")
    if prog < 3:
        res["apply_progress"] = do_applies(cli, my_id, log, dry_run)
    prog, _ = mission_prog(cli, "46020")
    if prog < 3:
        res["listing_progress"] = do_listings(cli, log, dry_run)
    # 6) 申請チェック＆承認
    res["accepted_incoming"] = check_incoming(cli, log, dry_run)
    claim_all(cli, log, dry_run)
    # 最終受取で生誕祭チケット（進捗ボーナス報酬）が新たに届いた場合に備え、
    # チケット描画→受取をもう1周回す（sweep.py と同じ型A対策 2026-11-19。
    # チケット所持時のみ描画し、コインは絶対に使わない）
    for _retry in range(3):
        drew_n, _got = sw.draw_birthday_tickets_once(cli, log, dry_run)
        if not drew_n:
            break
        res["draws"] = (res.get("draws") or 0) + drew_n
        log.append(f"birthday ticket retry: drew {drew_n} after final claim")
        claim_all(cli, log, dry_run)
        if dry_run:
            break
    # 最終状態
    ms = monthly_state(cli)
    res["monthly_completed"] = ms["completed"]
    res["monthly_bonus_coins"] = ms["bonus_coins_received"]
    res["monthly_remaining"] = [f"{m.get('name')} {m.get('progressCount')}/{m.get('targetCount')}"
                                for m in ms["remaining"]]
    st, cons = cli.get("/api/v1/cardPacks/consumptionItems")
    res["coins"] = ((cons or {}).get("coin") or {})
    res["open_listings"] = [f"{(t.get('listingCard') or {}).get('cardName')}"
                            for t in my_listings(cli)]
    owned, _ = sw.owned_cards(cli)
    res["owned_count"] = len(owned or [])
    res["star4"] = [c.get("cardName") for c in (owned or []) if c.get("cardRarityType") == 40]
    res["star4_mission_done"] = star4_done(cli)
    ex = exchange_state(cli)
    res["fan_tickets_left"] = ex["fan"] if ex else None
    # 7) 終了時清掃: 全ミッション消化・受取確認が終わったので、運用で出した
    #    公開募集（掲載・希望とも通常）を取り消して予約を解放する。
    #    清掃の失敗で全体を失敗扱いにしない（結果の記録に留める）。
    try:
        res["listings_cleanup"] = cleanup_my_listings(cli, log, dry_run)
        res["open_listings"] = [f"{(t.get('listingCard') or {}).get('cardName')}"
                                for t in my_listings(cli)]
    except Exception as e:
        log.append(f"listings cleanup FAILED {e!r}")
        res["listings_cleanup"] = {"error": repr(e)}
    return res

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", type=int, default=None)
    ap.add_argument("--accounts", type=str, default=None,
                    help="comma list, default 38,39,40,41,43,44,45")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with open(os.path.join(HERE, "accounts.json")) as f:
        accounts = json.load(f)
    if args.only is not None:
        nums = [args.only]
    elif args.accounts:
        nums = [int(x) for x in args.accounts.split(",")]
    else:
        nums = TARGETS
    pw = sw.get_password()
    if not pw:
        print("no password", file=sys.stderr)
        return 2
    day = datetime.now().strftime("%Y-%m-%d")
    outdir = os.path.join(HERE, "results", day)
    os.makedirs(outdir, exist_ok=True)
    total_accepted = 0
    for n in nums:
        email = accounts.get(str(n))
        if not email:
            print(f"[{n}] no email")
            continue
        print(f"[{n}] finish missions {'(dry-run)' if args.dry_run else ''} ...", flush=True)
        try:
            res = run_one(n, email, pw, args.dry_run)
        except Exception as e:
            res = {"account": n, "errors": [f"UNEXPECTED {e!r}"], "log": []}
        total_accepted += res.get("accepted_incoming") or 0
        with open(os.path.join(outdir, f"finish-{n:02d}.json"), "w") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print(f"[{n}] monthly={res.get('monthly_completed')}/30 bonus_coins={res.get('monthly_bonus_coins')} "
              f"x={res.get('x_account')} apply={res.get('apply_progress')} listings={res.get('open_listings')} "
              f"draws={res.get('draws')} exchanged={res.get('exchanged_tickets')} "
              f"star4_mission={res.get('star4_mission_done')} fan_left={res.get('fan_tickets_left')} "
              f"coins={res.get('coins')}" +
              (f" | ERR: {'; '.join(res.get('errors') or [])}" if res.get("errors") else ""))
    # トレード承認で所持が動いた場合は、バッチ完了時に所持スナップショットを最新化する
    # （ユーザー指示 2026-11-14: 所持カードのデータはトレード処理をする度に入れ替える）
    if not args.dry_run and total_accepted:
        r = subprocess.run([sys.executable, os.path.join(HERE, "inventory_snapshot.py")],
                           capture_output=True, text=True, cwd=HERE)
        print(f"snapshot updated after {total_accepted} trade accept(s) (rc={r.returncode})")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
