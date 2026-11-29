"""Password hashing, encryption at rest, signatures, and signed short-lived links."""
import base64
import hashlib
import hmac
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import settings

_ph = PasswordHasher()


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, pw)
    except (VerificationError, InvalidHashError):
        return False


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(("enc:" + settings.secret_key).encode()).digest())
    return Fernet(key)


def encrypt(plain: str | None) -> str | None:
    if not plain:
        return None
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return None


def hmac_sha256_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_meta_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Meta sends X-Hub-Signature-256: sha256=<hex hmac of raw body with app secret>."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac_sha256_hex(app_secret, body)
    return hmac.compare_digest(expected, header.split("=", 1)[1])


def verify_razorpay_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header:
        return False
    return hmac.compare_digest(hmac_sha256_hex(secret, body), header)


# --- Short-lived signed links (KYC documents) ---
_serializer = URLSafeTimedSerializer(settings.secret_key, salt="private-file")


def sign_private(doc_id: int) -> str:
    return _serializer.dumps({"d": doc_id})


def unsign_private(token: str, max_age: int = 300) -> int | None:
    try:
        return int(_serializer.loads(token, max_age=max_age)["d"])
    except (BadSignature, SignatureExpired, KeyError, ValueError):
        return None


# --- Login rate limit (per process, per IP) ---
class RateLimiter:
    def __init__(self, max_attempts: int, window: int):
        self.max = max_attempts
        self.window = window
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.max:
            return False
        q.append(now)
        return True

    def reset(self, key: str) -> None:
        self.hits.pop(key, None)


login_limiter = RateLimiter(settings.login_max_attempts, settings.login_window_seconds)
