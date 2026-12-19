"""Encrypted backup of the owner's YouTube, Instagram and Discord logins."""
import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

KINDS = ("youtube", "instagram", "discord")

_DESKTOP_UA = os.getenv("MIDVOX_BROWSER_USER_AGENT") or os.getenv(
    "DISCORD_USER_AGENT"
) or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
# Must match the bump worker's browser UA so the token is not validated as one
# client and then used by another.
_DISCORD_UA = os.getenv("DISCORD_USER_AGENT") or (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
_INSTAGRAM_UA = (
    "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; "
    "SM-G991B; o1s; exynos2100; en_US; 458229237)"
)


def session_ids(kind):
    legacy = kind + ":" + os.getenv("DISCORD_CLIENT_ID", "midvox")
    owners = re.findall(r"\d{17,20}", os.getenv("OWNER_IDS", ""))
    if owners:
        return [kind + ":owner:" + owners[0], legacy]
    return [legacy]


def _path(kind):
    if kind == "discord":
        return Path("/tmp/midvox-discord-login.json")
    # YouTube and Instagram share Cobalt's cookie store.
    return Path(os.getenv("COOKIE_PATH", "/tmp/midvox-youtube-cookies.json"))


def _key(kind):
    return "token" if kind == "discord" else kind


def _fetch(url, headers, timeout=8):
    """Return (status, final_url, body); status 0 means the host was unreachable."""
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.geturl(), response.read(500_000)
    except urllib.error.HTTPError as error:
        return error.code, url, error.read(200_000)
    except Exception:
        return 0, url, b""


def _header_value(saved, kind):
    value = saved.get(kind) if isinstance(saved, dict) else None
    if isinstance(value, list):
        value = value[0] if value else ""
    return value if isinstance(value, str) else ""


def _usable_saved_login(kind, saved):
    """Return True unless the provider definitively rejects the saved login.

    Boot validation runs before the WARP tunnel is up, so a datacenter IP can
    return consent pages, bot checks, rate limits or 5xx errors that say
    nothing about the credential. Keep the saved login unless the response is
    unambiguous: Discord only rejects with 401, YouTube only when it redirects
    to Google's sign-in page, and Instagram rejects with 401 or a signed-out
    200 response. Restoring a possibly good session is safer than discarding it
    and leaving downloads anonymous until the owner signs in again.
    """
    try:
        if kind == "discord":
            token = saved.get("token") if isinstance(saved, dict) else ""
            if not isinstance(token, str) or not token.strip():
                return False
            status, _, _ = _fetch(
                "https://discord.com/api/v10/users/@me",
                {"Authorization": token, "User-Agent": _DISCORD_UA},
            )
            return status != 401
        header = _header_value(saved, kind)
        if not header:
            return False
        if kind == "instagram":
            status, _, body = _fetch(
                "https://i.instagram.com/api/v1/accounts/current_user/",
                {"Cookie": header, "X-IG-App-ID": "1217981644879628",
                 "User-Agent": _INSTAGRAM_UA},
            )
            if status == 401:
                return False
            if status == 200:
                try:
                    payload = json.loads(body.decode("utf-8", "replace"))
                except (AttributeError, UnicodeDecodeError, ValueError):
                    # An HTML challenge page is not proof the cookies signed out.
                    return True
                if not isinstance(payload, dict):
                    return True
                if payload.get("require_login") is True:
                    return False
                if "user" in payload:
                    return payload.get("user") is not None
                if payload.get("status") == "ok" or not payload:
                    return False
                return True
            return True
        status, final_url, body = _fetch(
            "https://www.youtube.com/account",
            {"Cookie": header, "User-Agent": _DESKTOP_UA,
             "Accept-Language": "en-US,en;q=0.9"},
        )
        if status == 0:
            return True
        return "accounts.google.com" not in (final_url or "").lower()
    except Exception:
        return True


def _database_names():
    base = (os.getenv("MONGO_DB_NAME") or "midvox").strip().strip('"').strip("'") or "midvox"
    user = (os.getenv("USER_DB_NAME") or f"{base}_users").strip().strip('"').strip("'")
    system = (os.getenv("SYSTEM_DB_NAME") or base).strip().strip('"').strip("'")
    return user or f"{base}_users", system or base


def transfer(restore=False, kind="youtube"):
    if kind not in KINDS:
        raise ValueError("Unsupported login kind")
    from cryptography.fernet import Fernet
    from pymongo import MongoClient
    uri, secret = os.getenv("MONGO_URI"), os.getenv("NEXTAUTH_SECRET")
    if not uri or not secret:
        return False
    cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))
    path = _path(kind)
    user_db, system_db = _database_names()
    with MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000,
                     socketTimeoutMS=5000) as client:
        collection = client[user_db].owner_login_sessions
        legacy_collection = (
            client[system_db].owner_login_sessions
            if system_db != user_db
            else collection
        )
        identities = session_ids(kind)
        identity = identities[0]
        if restore:
            record = None
            for key in identities:
                record = collection.find_one({"_id": key})
                if record:
                    break
            if not record and legacy_collection is not collection:
                # Migrate an encrypted owner login saved by the old shared
                # database into the dedicated user database.
                for key in identities:
                    record = legacy_collection.find_one({"_id": key})
                    if record:
                        collection.replace_one(
                            {"_id": identity},
                            {
                                "_id": identity,
                                "encrypted": record["encrypted"],
                                "saved_at": record.get("saved_at", datetime.now(timezone.utc)),
                            },
                            upsert=True,
                        )
                        legacy_collection.delete_one({"_id": record["_id"]})
                        break
            if not record:
                return False
            saved = json.loads(cipher.decrypt(record["encrypted"].encode()).decode())
            if not isinstance(saved, dict) or not saved.get(_key(kind)):
                return False
            if not _usable_saved_login(kind, saved):
                print(
                    f"{kind} login backup expired or signed out; skipping restore "
                    "so downloads use a fresh or anonymous route.",
                    flush=True,
                )
                return False
            # Restore only this service. YouTube and Instagram share one file,
            # so replacing it wholesale would erase the other session.
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(current, dict):
                    current = {}
            except (OSError, ValueError):
                current = {}
            if kind == "discord":
                contents = json.dumps(saved)
            else:
                current[kind] = saved[_key(kind)]
                contents = json.dumps(current)
            # Atomic replacement prevents Cobalt reading a half-written session.
            temporary = path.with_suffix(".pending")
            temporary.write_text(contents, encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(path)
            if record["_id"] != identity:
                collection.replace_one({"_id": identity}, {
                    "_id": identity, "encrypted": record["encrypted"],
                    "saved_at": record.get("saved_at", datetime.now(timezone.utc)),
                }, upsert=True)
        else:
            contents = path.read_text(encoding="utf-8")
            store = json.loads(contents)
            if not isinstance(store, dict) or not store.get(_key(kind)):
                return False
            if kind != "discord":
                # Keep each encrypted record limited to one service so a stale
                # YouTube backup can never restore over a newer Instagram login.
                contents = json.dumps({kind: store[_key(kind)]})
            collection.replace_one({"_id": identity}, {
                "_id": identity, "encrypted": cipher.encrypt(contents.encode()).decode(),
                "saved_at": datetime.now(timezone.utc),
            }, upsert=True)
            if legacy_collection is not collection:
                legacy_collection.delete_many({"_id": {"$in": identities}})
    return True


def clear(kind):
    """Remove one service's local credential and encrypted MongoDB backup."""
    if kind not in KINDS:
        raise ValueError("Unsupported login kind")
    path = _path(kind)
    if kind == "discord":
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    else:
        try:
            store = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            store = {}
        if not isinstance(store, dict):
            store = {}
        store.pop(kind, None)
        # YouTube and Instagram share one cookie file. Keep the other service.
        temporary = path.with_suffix(".pending")
        temporary.write_text(json.dumps(store), encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(path)

    uri = (os.getenv("MONGO_URI") or "").strip().strip('"').strip("'")
    if not uri:
        return True
    from pymongo import MongoClient
    user_db, system_db = _database_names()
    identities = session_ids(kind)
    with MongoClient(
        uri,
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=5000,
        socketTimeoutMS=5000,
    ) as client:
        for database in {user_db, system_db}:
            client[database].owner_login_sessions.delete_many(
                {"_id": {"$in": identities}}
            )
    return True


if __name__ == "__main__":
    try:
        for kind in KINDS:
            print(f"{kind} login restored from encrypted backup." if transfer(restore=True, kind=kind)
                  else f"No saved {kind} login backup.")
    except Exception:
        print("WARNING: Owner login backup unavailable; continuing startup.")
