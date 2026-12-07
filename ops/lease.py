"""Single-process write lease for contract ops.

Read-only ops never touch the lease. A write op must hold it; a second holder
gets LEASE_BUSY unless it forces a takeover (mirrors the upstream 409/force UX
without sharing its implementation).
"""

import threading
import time

from .errors import OpsError

DEFAULT_TTL_S = 600.0


class Lease:
    def __init__(self, ttl_s=DEFAULT_TTL_S):
        self._lock = threading.Lock()
        self._ttl = float(ttl_s)
        self._holder = None
        self._scope = None
        self._expires_at = 0.0
        self._since = None
        self._renewals = 0
        self._stale_reclaimed = 0

    def _alive(self):
        return self._holder is not None and time.time() < self._expires_at

    def acquire(self, holder, scope=None, force=False, ttl_s=None):
        holder = str(holder or "unknown")
        with self._lock:
            if self._alive() and self._holder != holder and not force:
                raise OpsError(
                    "LEASE_BUSY",
                    "write lease is held by %s" % self._holder,
                    hint="wait, release it, or retry with force=true",
                    holder=self._holder,
                    scope=self._scope,
                )
            if self._holder == holder:
                self._renewals += 1
            else:
                was_stale = self._holder is not None and not self._alive()
                if was_stale:
                    self._stale_reclaimed += 1
                self._holder = holder
                self._since = time.time()
                self._renewals = 0
            self._scope = scope
            self._expires_at = time.time() + float(ttl_s or self._ttl)
            return self.status()

    def release(self, holder=None):
        with self._lock:
            if holder and self._holder and holder != self._holder:
                raise OpsError("LEASE_NOT_YOURS", "lease is held by %s" % self._holder, holder=self._holder)
            self._holder = None
            self._scope = None
            self._expires_at = 0.0
            self._since = None
            return self.status()

    def status(self):
        alive = self._alive()
        return {
            "active": alive,
            "holder": self._holder if alive else None,
            "scope": self._scope if alive else None,
            "expiresInMs": int(max(0.0, self._expires_at - time.time()) * 1000) if alive else 0,
            "ttlMs": int(self._ttl * 1000),
            "since": self._since,
            "renewals": self._renewals,
            "staleReclaimed": self._stale_reclaimed,
        }


LEASE = Lease()
