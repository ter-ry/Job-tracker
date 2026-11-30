# PyInstaller onedir build. The installer packages this directory, keeping
# the executable and bundled runtime separate from the user's AppData data.
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs, collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parents[1]

datas = [
    (str(REPO_ROOT / "templates"), "templates"),
    (str(REPO_ROOT / "static"), "static"),
    (str(REPO_ROOT / "sources"), "sources"),
    (str(REPO_ROOT / "services"), "services"),
    (str(REPO_ROOT / "db"), "db"),
    (str(REPO_ROOT / "release_packaging/windows/VERSION.txt"), "."),
]
datas += collect_data_files("tls_client")
binaries = collect_dynamic_libs("tls_client")
jobspy_datas, jobspy_binaries, jobspy_hiddenimports = collect_all("jobspy")
datas += jobspy_datas
binaries += jobspy_binaries
hiddenimports = [
    "app",
    "version",
    "release_packaging.windows.launcher",
    "pandas._libs.tslibs.timedeltas",
    "pandas._libs.tslibs.np_datetime",
    "jobspy",
]
hiddenimports += collect_submodules("jobspy") + jobspy_hiddenimports
a = Analysis(
    [str(REPO_ROOT / "release_packaging/windows/launcher.py")],
    pathex=[str(REPO_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="JobTracker", debug=False, console=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="JobTracker")
