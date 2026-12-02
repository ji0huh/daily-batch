#!/usr/bin/env python3
"""新規アカウント用ミッション消化（APIのみ・LLMトークンほぼ0）。
sweep.py の巡回に加え、巡回では完了しないミッションを能動的に完了させる:
  1) sweep_account を1回実行（ログイン/ギフト/報酬受取/Xシェア/無料・チケット・コインガチャ/コレクション）
  2) 未完了なら「パックタイムラインにいいね」→ POST /api/v1/activities/{id}/like {isLiked:true}
     未完了なら「フォロー」→ 自分の1番アカウントを POST /api/v1/friends/{displayUserId}/follow/request
  3) ミッション報酬を再受取し、チケット/コインが増えていれば sweep_account をもう1回実行して全消費
結果は results/<当日>/new-NN.json に最小限だけ保存。
使い方: python3 new_account.py --only 51 [--dry-run] / --from 51 --to 55
前提: 対象アカウントが accounts.json に登録済みで、チュートリアル完了済みであること。
"""
import argparse, json, os, sys
from datetime import datetime
import sweep as sw

HERE = os.path.dirname(os.path.abspath(__file__))
_follow_target = None

MAIN_DISPLAY_ID = ""   # 本垢の displayUserId（忘却済み：値は保持しない）

def get_main_follow_target(password):
    """本垢の displayUserId。値は忘却済みのため保持しておらず、
    空を返す（do_follow 側で対象から外れる）。"""
    return MAIN_DISPLAY_ID

def get_follow_target(password, num=1):
    global _follow_target
    if _follow_target is None:
        _follow_target = {}
    if num in _follow_target:
        return _follow_target[num]
    with open(os.path.join(HERE, "accounts.json")) as f:
        accounts = json.load(f)
    cli = sw.Client(accounts[str(num)], password)
    cli.sign_in()
    st, prof = cli.get("/api/v1/accounts/profile")
    if st == 200:
        _follow_target[num] = (prof or {}).get("displayUserId")
    return _follow_target.get(num)

def mission_flags(cli):
    """(like_needed, follow_needed, claimable[(mid,name)]) を返す"""
    like_needed = follow_needed = False
    claimable = []
    st, mg = cli.get("/api/v1/missionGroups")
    for g in (mg or {}).get("missionGroups") or []:
        st, ms = cli.get(f"/api/v1/missions/{g.get('missionGroupId')}")
        for m in (ms or {}).get("missions") or []:
            if m.get("isLocked"):
                continue
            if m.get("isCompleted") and not m.get("isReceived"):
                claimable.append((m.get("missionId"), m.get("name")))
            if not m.get("isCompleted"):
                nm = m.get("name") or ""
                if "いいね" in nm:
                    like_needed = True
                if nm.startswith("フォローを") or nm == "フォロー申請する":
                    follow_needed = True
    return like_needed, follow_needed, claimable

def claim_all(cli, dry_run, log):
    got = []
    _, _, claimable = mission_flags(cli)
    for mid, nm in claimable:
        if dry_run:
            log.append(f"[dry] claim {mid} {nm}")
            continue
        st, b = cli.post(f"/api/v1/missions/{mid}/reward", {})
        log.append(f"claim {mid} {nm}: {st}")
        if st == 200:
            got.append(f"{mid}:{nm}")
    return got

def do_like(cli, dry_run, log, max_likes=20):
    # パックタイムライン（新規アカウントは home/activities が空のためこちらが本命）
    # マンスリーの「いいね20回」まで一気に消化する
    seen, done = set(), 0
    for pid in (153, 5, 1, 3, 4, 2, 6):
        if done >= max_likes:
            break
        st, b = cli.get(f"/api/v1/cardPacks/{pid}/timelines")
        for a in (b or {}).get("activities") or []:
            if done >= max_likes:
                break
            d = a.get("activityDetail") or {}
            aid = a.get("activityId")
            if not aid or aid in seen or d.get("isOwn") or d.get("isLiked"):
                continue
            seen.add(aid)
            if dry_run:
                log.append(f"[dry] like {aid}")
                done += 1
                continue
            st, rb = cli.post(f"/api/v1/activities/{aid}/like", {"isLiked": True})
            if st == 200:
                done += 1
            else:
                log.append(f"like {aid}: {st}")
    log.append(f"likes done={done}")
    return done > 0

def do_follow(cli, password, dry_run, log):
    # グループミッション「フォローを3人」まで、自分の1・2・3番＋本垢をフォロー
    # （本垢も対象に含める：ユーザー指示 2026-11-30）
    ok = 0
    targets = [(f"acct{tnum}", get_follow_target(password, tnum))
               for tnum in (1, 2, 3)]
    targets.append(("main", get_main_follow_target(password)))
    for label, target in targets:
        if not target:
            continue
        if dry_run:
            log.append(f"[dry] follow {label} {target}")
            ok += 1
            continue
        st, b = cli.post(f"/api/v1/friends/{target}/follow/request", {})
        # 400 code 451001 はフォロー済み（異常ではない）
        log.append(f"follow {label}: {st}" + ("" if st == 200 else f" {str(b)[:80]}"))
        if st == 200:
            ok += 1
    return ok > 0

def run_one(num, email, password, dry_run):
    log, extra_rewards = [], []
    res1 = sw.sweep_account(num, email, password, dry_run)
    log += [f"[sweep1] {l}" for l in res1.get("log", [])]
    cli = sw.Client(email, password)
    try:
        cli.sign_in()
    except Exception as e:
        return {"account": num, "log": log, "errors": res1.get("errors", []) + [f"relogin {e}"]}
    like_needed, follow_needed, _ = mission_flags(cli)
    if like_needed:
        do_like(cli, dry_run, log)
    if follow_needed:
        do_follow(cli, password, dry_run, log)
    extra_rewards = claim_all(cli, dry_run, log)
    res2 = None
    if extra_rewards and not dry_run:
        # 報酬のチケット/コインを同回で全消費するため再巡回
        res2 = sw.sweep_account(num, email, password, dry_run)
        log += [f"[sweep2] {l}" for l in res2.get("log", [])]
    final = res2 or res1
    return {"account": num, "displayName": final.get("displayName"),
            "draws": (res1.get("draws") or []) + ((res2 or {}).get("draws") or []),
            "rewards": (res1.get("rewards") or []) + extra_rewards + ((res2 or {}).get("rewards") or []),
            "inventory_limited": final.get("inventory_limited"),
            "errors": (res1.get("errors") or []) + ((res2 or {}).get("errors") or []),
            "log": log}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", type=int, default=None)
    ap.add_argument("--from", dest="frm", type=int, default=None)
    ap.add_argument("--to", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with open(os.path.join(HERE, "accounts.json")) as f:
        accounts = json.load(f)
    if args.only is not None:
        nums = [args.only]
    elif args.frm is not None:
        nums = [n for n in sorted(int(k) for k in accounts)
                if n >= args.frm and (args.to is None or n <= args.to)]
    else:
        ap.error("specify --only N or --from N [--to M]")
    pw = sw.get_password()
    if not pw:
        print("SUKISUKI_PASSWORD がありません", file=sys.stderr)
        return 2
    day = datetime.now().strftime("%Y-%m-%d")
    outdir = os.path.join(HERE, "results", day)
    os.makedirs(outdir, exist_ok=True)
    for n in nums:
        email = accounts.get(str(n))
        if not email:
            print(f"[{n}] no email in accounts.json")
            continue
        print(f"[{n}] new-account missions {'(dry-run)' if args.dry_run else ''} ...", flush=True)
        try:
            res = run_one(n, email, pw, args.dry_run)
        except Exception as e:
            res = {"account": n, "errors": [f"UNEXPECTED {e!r}"], "log": []}
        with open(os.path.join(outdir, f"new-{n:02d}.json"), "w") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print(f"[{n}] done draws={len(res.get('draws') or [])} rewards={len(res.get('rewards') or [])} " +
              f"limited={len(res.get('inventory_limited') or [])}" +
              (f" | ERR: {'; '.join(res.get('errors') or [])}" if res.get("errors") else ""))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
