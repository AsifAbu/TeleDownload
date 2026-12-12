"""Make Telethon use OpenSSL for encryption on Android. Import before telethon.

Every byte from Telegram is AES-encrypted. Telethon decrypts with the native
`cryptg` module or with OpenSSL (found via ctypes.util.find_library('ssl')),
and otherwise falls back to pure-Python `pyaes`, which tops out around 1 MB/s
on a phone CPU. On Android find_library() always returns None (there is no
ldconfig/gcc to search with), so Telethon silently used pyaes even though the
APK ships OpenSSL (libssl.so / libcrypto.so). This teaches find_library to
locate those bundled libraries, which makes decryption many times faster.
"""

import ctypes
import ctypes.util

# Library names to try, newest first, when the normal lookup finds nothing.
_CANDIDATES = {
    'ssl': ('libssl.so', 'libssl.so.3', 'libssl.so.1.1'),
    'crypto': ('libcrypto.so', 'libcrypto.so.3', 'libcrypto.so.1.1'),
}

_original_find_library = ctypes.util.find_library


def _loadable(name):
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def _find_library(name):
    found = _original_find_library(name)
    if found is None:
        for candidate in _CANDIDATES.get(name, ()):
            if _loadable(candidate):
                return candidate
    return found


def enable():
    """Install the lookup fallback (idempotent)."""
    ctypes.util.find_library = _find_library


def backend():
    """Which AES implementation Telethon ended up with: cryptg, libssl or pyaes."""
    from telethon.crypto import aes, libssl
    if aes.cryptg is not None:
        return 'cryptg'
    if libssl.encrypt_ige and libssl.decrypt_ige:
        return 'libssl'
    return 'pyaes'


enable()
