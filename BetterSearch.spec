# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec.

Build with:

    pyinstaller BetterSearch.spec

Produces a one-file, windowed dist/BetterSearch.exe.

Three notes worth keeping:

* `bettersearch.toml` is intentionally NOT bundled. It stays beside the exe as
  an editable file, so ranking weights and endpoints can be retuned without a
  rebuild — and so the exe itself carries no supplier internals.
* `keyring` and `lxml` resolve backends at runtime in ways PyInstaller's static
  analysis cannot see, hence the hiddenimports below. Dropping them produces an
  exe that builds cleanly and then fails on first launch.
* PySide6 is bundled under the LGPL. The excludes list drops the Qt modules
  this app does not use — QML, WebEngine, Multimedia, 3D and friends — which is
  worth roughly 100 MB in the one-file exe.
"""

import os

# A folder build starts noticeably faster than a one-file build, which has to
# unpack itself into a temp directory on every launch, and it can be patched in
# place. Set BETTERSEARCH_ONEDIR=1 (or use build.ps1 -OneDir) for a field test;
# the default stays one-file because a single portable exe is easier to hand to
# someone.
ONEDIR = os.environ.get('BETTERSEARCH_ONEDIR') == '1'

a = Analysis(
    ['run_bettersearch.py'],
    pathex=[],
    binaries=[],
    # The window icon is bundled so the running app can set it; the .ico is
    # also passed to EXE() below for the file icon in Explorer.
    datas=[('icon2.ico', '.')],
    hiddenimports=[
        # keyring chooses its backend at runtime; Windows Credential Manager is
        # the one that matters here, but the chainer and fail backends are
        # imported during selection.
        'keyring.backends.Windows',
        'keyring.backends.chainer',
        'keyring.backends.fail',
        # BeautifulSoup selects the lxml parser by name, so these are never
        # statically referenced.
        'lxml._elementpath',
        'lxml.etree',
        'bs4.builder._lxml',
        # Imported via try/except in config.py for Python 3.10 and older.
        'tomli',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Nothing here plots or crunches arrays. Excluding these keeps the
        # one-file exe from ballooning if they happen to be installed in the
        # build environment.
        'numpy', 'pandas', 'matplotlib', 'PIL', 'pytest', 'setuptools',
        'tkinter',
        # PySide6 pulls in a large surface by default. This app uses only
        # QtCore / QtGui / QtWidgets, and dropping the rest takes roughly
        # 100 MB off the one-file exe. Remove an entry from this list if a
        # future feature needs that module.
        'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuick3D',
        'PySide6.QtQuickWidgets', 'PySide6.QtWebEngineCore',
        'PySide6.QtWebEngineWidgets', 'PySide6.QtWebEngineQuick',
        'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
        'PySide6.Qt3DCore', 'PySide6.Qt3DRender', 'PySide6.QtCharts',
        'PySide6.QtDataVisualization', 'PySide6.QtSql', 'PySide6.QtTest',
        'PySide6.QtDesigner', 'PySide6.QtBluetooth', 'PySide6.QtPositioning',
        'PySide6.QtSerialPort', 'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets',
        'PySide6.QtPdf', 'PySide6.QtPdfWidgets',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

common = dict(
    name='BetterSearch',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX and Qt's DLLs are a known-bad combination: compressed Qt binaries
    # produce launches that fail with no error at all on some machines. Not
    # worth the saved megabytes on a tool that has to work at a counter.
    upx=False,
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon2.ico'],
)

if ONEDIR:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **common)
    coll = COLLECT(
        exe, a.binaries, a.datas,
        strip=False, upx=False, upx_exclude=[], name='BetterSearch',
    )
else:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        runtime_tmpdir=None, **common,
    )
