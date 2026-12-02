#!/usr/bin/env python3
"""GitHub Actions ランナーからゲームAPIへ直接届くかの最小プローブ。
アカウント31でサインイン + loginUser だけを行い、結果を
probe-result.json に書く。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sweep as sw  # noqa: E402


def main():
    with open(os.path.join(sw.HERE, "accounts.json")) as f:
        accounts = json.load(f)
    email = accounts.get("31")
    pw = sw.get_password()
    result = {"account": 31}
    try:
        cli = sw.Client(email, pw)
        cli.sign_in()
        st, lu = cli.get("/api/v1/accounts/loginUser")
        result.update({"ok": st == 200, "status": st,
                       "user": (lu or {}).get("userName")})
    except Exception as e:
        result.update({"ok": False, "error": repr(e)[:200]})
    with open(os.path.join(sw.HERE, "probe-result.json"), "w") as f:
        json.dump(result, f, ensure_ascii=False)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
