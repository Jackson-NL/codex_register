"""把 verdict-anger-oaf@duck.com 加入自定义邮箱池（settings 层 + 持久化表）。"""
import sqlite3
import sys

sys.path.insert(0, r"D:\PRO\openai-register\backend")

ADDRESS = "verdict-anger-oaf@duck.com"

# 1) settings 层是 .env 的 CF_TEMP_EMAIL_CUSTOM_POOL —— 直接改 .env
env_path = r"D:\PRO\openai-register\backend\.env"
with open(env_path, "r", encoding="utf-8") as f:
    lines = f.readlines()
found = False
for i, line in enumerate(lines):
    if line.startswith("CF_TEMP_EMAIL_CUSTOM_POOL="):
        current = line.split("=", 1)[1].strip()
        pool = [x.strip() for x in current.split(",") if x.strip()]
        if ADDRESS not in pool:
            pool.append(ADDRESS)
        lines[i] = "CF_TEMP_EMAIL_CUSTOM_POOL=" + ",".join(pool) + "\n"
        found = True
        print("env pool ->", pool)
        break
if not found:
    lines.append("CF_TEMP_EMAIL_CUSTOM_POOL=" + ADDRESS + "\n")
    print("env pool -> appended new line")
with open(env_path, "w", encoding="utf-8") as f:
    f.writelines(lines)

# 2) 同步持久化表：直接 upsert 一行 unused
con = sqlite3.connect(r"D:\PRO\openai-register\backend\data\openai_register.db")
exists = con.execute(
    "SELECT id, status FROM custom_mailboxes WHERE address=?", (ADDRESS,)
).fetchone()
if exists is None:
    con.execute(
        "INSERT INTO custom_mailboxes (address, active, status, last_error, created_at, updated_at) "
        "VALUES (?, 1, 'unused', '', datetime('now'), datetime('now'))",
        (ADDRESS,),
    )
    print("db: inserted unused row for", ADDRESS)
else:
    con.execute(
        "UPDATE custom_mailboxes SET status='unused', active=1, allocated_at=NULL, "
        "used_at=NULL, attempt_count=0, last_error='', updated_at=datetime('now') "
        "WHERE address=?",
        (ADDRESS,),
    )
    print("db: reset existing row", exists, "-> unused")
con.commit()
print(con.execute("SELECT id, address, status FROM custom_mailboxes WHERE address=?", (ADDRESS,)).fetchall())
con.close()
