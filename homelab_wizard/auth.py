"""Código de instalação, senha do painel e sessões."""

import hashlib
import hmac
import os
import secrets
import threading
import time

from .errors import WizardError

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sem 0/O, 1/I/L
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 5
LOCK_SECONDS = 60


def new_setup_code():
    raw = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_code(code):
    return "".join(c for c in str(code).upper() if c in ALPHABET)


def hash_secret(value):
    salt = os.urandom(16)
    digest = hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def check_secret(value, stored):
    if not stored:
        return False
    salt, digest = stored.split(":")
    got = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(got.hex(), digest)


class Auth:
    def __init__(self, store, clock=time.monotonic):
        self.store = store
        self.clock = clock
        self.sessions = {}
        self.failures = 0
        self.locked_until = 0.0
        self.lock = threading.Lock()

    def _guard(self, check):
        # Uma tentativa por vez: o limite vale para a soma de todos os clientes.
        with self.lock:
            now = self.clock()
            if now < self.locked_until:
                raise WizardError("login_locked", 429, seconds=int(self.locked_until - now) + 1)
            if check():
                self.failures = 0
                token = secrets.token_urlsafe(32)
                self.sessions = {t: e for t, e in self.sessions.items() if e > now}
                self.sessions[token] = now + SESSION_SECONDS
                return token
            self.failures += 1
            if self.failures >= MAX_FAILURES:
                self.failures = 0
                self.locked_until = now + LOCK_SECONDS
            raise WizardError("login_wrong", 401)

    def code_active(self):
        return bool(self.store.setup_code)

    def login_code(self, code):
        stored = self.store.setup_code
        return self._guard(lambda: check_secret(normalize_code(code), stored))

    def login_password(self, username, password):
        expected = self.store.config["username"]
        stored = self.store.secret("password_hash")

        def check():
            ok = check_secret(password, stored)
            return ok and hmac.compare_digest(username.encode(), expected.encode())

        return self._guard(check)

    def valid(self, token):
        with self.lock:
            return self.sessions.get(token or "", 0) > self.clock()

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def logout_others(self, token):
        with self.lock:
            self.sessions = {t: e for t, e in self.sessions.items() if t == token}
