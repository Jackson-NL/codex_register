"""一次性运维：把 verdict-anger-oaf@duck.com 从 used 复位为 unused（用户明确要求重试注册）。"""
import sqlite3

con = sqlite3.connect(r"backend/data/openai_register.db")
cur = con.execute(
    "UPDATE custom_mailboxes SET status='unused', allocated_at=NULL, used_at=NULL, "
    "attempt_count=0, recycle_count=0, account_id=NULL, last_error='' "
    "WHERE address='verdict-anger-oaf@duck.com'"
)
con.commit()
print("updated rows:", cur.rowcount)
print(con.execute("SELECT id, address, status, recycle_count FROM custom_mailboxes").fetchall())
con.close()
