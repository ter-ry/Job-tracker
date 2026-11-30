from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs, collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parents[1]

datas = collect_data_files("tls_client")
binaries = collect_dynamic_libs("tls_client")
jobspy_datas, jobspy_binaries, jobspy_hiddenimports = collect_all("jobspy")
datas += jobspy_datas
binaries += jobspy_binaries

a = Analysis(
    [str(REPO_ROOT / "release_packaging/windows/jobspy_probe.py")],
    pathex=[str(REPO_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(["jobspy"] + collect_submodules("jobspy") + jobspy_hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="JobSpyProbe", debug=False, console=True)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="JobSpyProbe")
