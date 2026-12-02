#!/bin/sh
# accounts.list（番号のみ）から accounts.json を生成する。
# メールアドレスは全件が規則通り（<番号>kawaii@catcat.uk、3001のみ gmail）
# であることを確認済み。パスワードは置かず、環境変数 SUKISUKI_PASSWORD
# （GitHub Secrets）から get_password() が読む。
set -eu
cd "$(dirname "$0")"
python3 - <<'EOF'
nums = [int(x) for x in open("accounts.list").read().replace("\n", ",").split(",") if x.strip()]
accounts = {}
for n in nums:
    domain = "gmail.com" if n == 3001 else "catcat.uk"
    accounts[str(n)] = f"{n}kawaii@{domain}"
import json
with open("accounts.json", "w") as f:
    json.dump(accounts, f)
print(f"accounts.json built: {len(accounts)} accounts")
EOF
