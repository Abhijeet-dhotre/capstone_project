import os
import sys
import sqlite3
import secrets
import hashlib
from datetime import datetime

DB_PATH = os.getenv("DB_PATH", "conversations.db")


def init_devices_table(conn):
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL,
        claim_pin TEXT UNIQUE NOT NULL,
        owner_user_id INTEGER,
        child_name TEXT DEFAULT 'My SafeToy',
        voice TEXT DEFAULT 'female',
        private_mode INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        claimed_at TEXT
    )""")
    conn.commit()


def create_device():
    conn = sqlite3.connect(DB_PATH)
    init_devices_table(conn)

    device_id = "ST-" + secrets.token_hex(4).upper()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    # Generate unique 6-digit claim PIN
    while True:
        claim_pin = f"{secrets.randbelow(900000) + 100000}"
        exists = conn.execute(
            "SELECT 1 FROM devices WHERE claim_pin = ?", (claim_pin,)
        ).fetchone()
        if not exists:
            break

    now = datetime.utcnow().isoformat()
    conn.execute(
        """INSERT INTO devices (device_id, token_hash, claim_pin, created_at)
           VALUES (?, ?, ?, ?)""",
        (device_id, token_hash, claim_pin, now),
    )
    conn.commit()
    conn.close()

    print("\n=======================================================")
    print("  NEW SAFETOY DEVICE PROVISIONED")
    print("=======================================================")
    print(f"  Device ID    : {device_id}")
    print(f"  Device Token : {raw_token}")
    print(f"  Claim PIN    : {claim_pin}  (Print this on the box!)")
    print("=======================================================")
    print("  Flash these lines into SafeToy_v10_Production.ino:")
    print(f'    const char* DEVICE_ID    = "{device_id}";')
    print(f'    const char* DEVICE_TOKEN = "{raw_token}";')
    print("=======================================================\n")


def list_devices():
    if not os.path.exists(DB_PATH):
        print("No database found yet. Run: python manage_devices.py create")
        return
    conn = sqlite3.connect(DB_PATH)
    init_devices_table(conn)
    rows = conn.execute(
        "SELECT device_id, claim_pin, owner_user_id, child_name, voice, private_mode, created_at FROM devices ORDER BY created_at DESC"
    ).fetchall()
    conn.close()

    if not rows:
        print("No devices provisioned yet.")
        return

    print(f"\n{'DEVICE ID':<14} {'PIN':<8} {'OWNER':<8} {'NAME':<16} {'VOICE':<8} {'PRIVATE':<8}")
    print("-" * 68)
    for r in rows:
        owner = str(r[2]) if r[2] is not None else "UNCLAIMED"
        priv = "YES" if r[5] else "NO"
        print(f"{r[0]:<14} {r[1]:<8} {owner:<8} {(r[3] or ''):<16} {r[4]:<8} {priv:<8}")
    print()


def revoke_device(device_id):
    conn = sqlite3.connect(DB_PATH)
    init_devices_table(conn)
    cur = conn.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    conn.commit()
    conn.close()
    if cur.rowcount:
        print(f"Revoked and removed device {device_id}.")
    else:
        print(f"Device {device_id} not found.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage:")
        print("  python manage_devices.py create")
        print("  python manage_devices.py list")
        print("  python manage_devices.py revoke <DEVICE_ID>")
        sys.exit(0)

    cmd = sys.argv[1].lower()
    if cmd == "create":
        create_device()
    elif cmd == "list":
        list_devices()
    elif cmd == "revoke" and len(sys.argv) >= 3:
        revoke_device(sys.argv[2])
    else:
        print("Unknown command. Use: create, list, or revoke <DEVICE_ID>")
