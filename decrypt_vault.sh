#!/bin/sh
# vault.enc.b64 を復号して accounts.json と .password を用意する。
# 復号キーは環境変数 VAULT_KEY（GitHub Secrets）から受け取る。
set -eu
cd "$(dirname "$0")"
base64 -d vault.enc.b64 | openssl enc -d -aes-256-cbc -pbkdf2 -pass env:VAULT_KEY -out vault.json
python3 - <<'EOF'
import json, os
v = json.load(open("vault.json"))
with open("accounts.json", "w") as f:
    json.dump(v["accounts"], f)
fd = os.open(".password", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(v["password"])
os.remove("vault.json")
print(f"vault decrypted: {len(v['accounts'])} accounts")
EOF
