"""fast_crypto.py: OpenSSL is found even where find_library() can't search (Android)."""

import ctypes.util
import os

import fast_crypto


def test_android_style_lookup_falls_back_to_bundled_lib(monkeypatch):
    monkeypatch.setattr(fast_crypto, '_original_find_library', lambda name: None)
    loaded = []

    def fake_loadable(name):
        loaded.append(name)
        return name == 'libssl.so'
    monkeypatch.setattr(fast_crypto, '_loadable', fake_loadable)
    assert fast_crypto._find_library('ssl') == 'libssl.so'
    assert loaded == ['libssl.so']


def test_tries_versioned_names(monkeypatch):
    monkeypatch.setattr(fast_crypto, '_original_find_library', lambda name: None)
    monkeypatch.setattr(fast_crypto, '_loadable', lambda name: name == 'libssl.so.3')
    assert fast_crypto._find_library('ssl') == 'libssl.so.3'


def test_nothing_loadable_returns_none(monkeypatch):
    monkeypatch.setattr(fast_crypto, '_original_find_library', lambda name: None)
    monkeypatch.setattr(fast_crypto, '_loadable', lambda name: False)
    assert fast_crypto._find_library('ssl') is None


def test_normal_lookup_wins(monkeypatch):
    monkeypatch.setattr(fast_crypto, '_original_find_library', lambda name: '/usr/lib/libssl.so')
    assert fast_crypto._find_library('ssl') == '/usr/lib/libssl.so'


def test_other_libraries_untouched(monkeypatch):
    monkeypatch.setattr(fast_crypto, '_original_find_library', lambda name: None)
    assert fast_crypto._find_library('z') is None


def test_enabled_on_import():
    assert ctypes.util.find_library is fast_crypto._find_library


def test_backend_is_native_here():
    # On this machine OpenSSL (or cryptg) must be picked, never pure Python.
    assert fast_crypto.backend() in ('libssl', 'cryptg')


def test_native_aes_round_trip():
    from telethon.crypto import AES
    key, iv, data = os.urandom(32), os.urandom(32), os.urandom(1024 * 64)
    assert AES.decrypt_ige(AES.encrypt_ige(data, key, iv), key, iv) == data
