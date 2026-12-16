"""One live bump session across every running container.

A deploy briefly runs the old and new containers together. Both connect to
Discord's gateway with the same account, and Discord treats the duplicate
session as suspicious and invalidates the user token. A short lease in MongoDB
makes exactly one worker the owner; the others wait instead of connecting.

The lease key is deliberately stable and is not derived from the user token.
Rotating USER_TOKEN while an old container was still alive used to produce two
different lease keys, so both containers connected with the same account and
Discord revoked it. Set BUMP_LEASE_KEY only when two separate deployments need
to bump different accounts against the same MongoDB database.
"""

import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

LEASE_SECONDS = 60
RENEW_SECONDS = 20


def _mongo_client():
    from pymongo import MongoClient

    uri = (os.getenv("MONGO_URI") or "").strip().strip('"').strip("'")
    if not uri.startswith(("mongodb://", "mongodb+srv://")):
        return None
    return MongoClient(
        uri,
        serverSelectionTimeoutMS=4000,
        connectTimeoutMS=4000,
        socketTimeoutMS=4000,
    )


class BumpLease:
    """A MongoDB-backed lease shared by every worker for this deployment."""

    def __init__(self, token=None):
        # token is accepted for existing callers; the lease key stays stable
        # across rotations so two live gateways cannot coexist.
        # Keep the key independent of the token so rotating USER_TOKEN cannot
        # let an old and a new container hold two live gateways at once.
        self.id = (os.getenv("BUMP_LEASE_KEY") or "discord:bump").strip()
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        database = (
            (os.getenv("MONGO_DB_NAME") or "midvox").strip().strip('"').strip("'")
            or "midvox"
        )
        self.client = None
        self.collection = None
        self.database = database

    def acquire(self):
        """Return True when this process may run the bump worker."""
        try:
            client = _mongo_client()
            if client is None:
                # Without Mongo there is no shared state to coordinate with.
                # Running is better than silently disabling bump.
                return True
            self.client = client
            self.collection = client[self.database].bump_leases
            try:
                self.collection.create_index("expires_at", expireAfterSeconds=0)
            except Exception:
                pass
            now = datetime.now(timezone.utc)
            try:
                document = self.collection.find_one_and_update(
                    {
                        "_id": self.id,
                        "$or": [
                            {"expires_at": {"$lt": now}},
                            {"owner": self.owner},
                        ],
                    },
                    {
                        "$set": {
                            "owner": self.owner,
                            "expires_at": now + timedelta(seconds=LEASE_SECONDS),
                            "updated_at": now,
                        }
                    },
                    upsert=True,
                    return_document=True,
                )
            except Exception as error:
                if type(error).__name__ == "DuplicateKeyError":
                    return False
                # A transient database error must never grant a second live
                # Discord session. Wait and let the supervisor retry.
                print(
                    f"[bump-lease] could not acquire lease ({type(error).__name__}); waiting",
                    flush=True,
                )
                return False
            return bool(document and document.get("owner") == self.owner)
        except Exception as error:
            print(
                f"[bump-lease] MongoDB unavailable ({type(error).__name__}); waiting",
                flush=True,
            )
            return False

    def renew(self):
        """Extend the lease; False means another worker took it over."""
        if self.collection is None:
            return True
        now = datetime.now(timezone.utc)
        try:
            result = self.collection.update_one(
                {"_id": self.id, "owner": self.owner},
                {
                    "$set": {
                        "expires_at": now + timedelta(seconds=LEASE_SECONDS),
                        "updated_at": now,
                    }
                },
            )
            return result.matched_count == 1
        except Exception:
            return True

    def release(self):
        if self.collection is not None:
            try:
                self.collection.delete_one({"_id": self.id, "owner": self.owner})
            except Exception:
                pass
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
