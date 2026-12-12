[app]

title = TG Video Downloader
package.name = tgvideodownloader
package.domain = org.tgdownloader
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,xml
# Unit tests and build output are not part of the app
source.exclude_dirs = tests,bin,.github
version = 1.0.0

requirements = python3,kivy,telethon==1.46.0,pyaes,rsa,pyasn1,pyjnius

android.permissions = INTERNET,WRITE_EXTERNAL_STORAGE,READ_EXTERNAL_STORAGE,ACCESS_NETWORK_STATE,FOREGROUND_SERVICE,FOREGROUND_SERVICE_DATA_SYNC,WAKE_LOCK,POST_NOTIFICATIONS
android.api = 33
android.minapi = 24
android.ndk_api = 24
android.build_tools_version = 34.0.0
android.archs = arm64-v8a

# Background downloads keep running when the app is left or the phone is locked
services = Downloader:download_service.py:foreground

android.intent_filters = intent_filter.xml

# App icon (replace with your own)
# icon.filename = %(source.dir)s/icon.png

orientation = portrait
fullscreen = 0

# Build settings
android.accept_sdk_license = True
android.skip_update = False

# Use SDL2 bootstrap (best for Kivy)
p4a.bootstrap = sdl2

# Logging
log_level = 2

[buildozer]
log_level = 2
warn_on_root = 1
