"""Verify wheel and sdist metadata, licenses and absence of generated credentials."""

import re
import tarfile
import zipfile
from pathlib import Path

license_text = Path("LICENSE").read_bytes()
assert b"Copyright (c) 2026 techytcm\n" in license_text
assert b"THE SOFTWARE IS PROVIDED" in license_text
assert Path("sdk/python/LICENSE").read_bytes() == license_text


def check(files):
    assert any(name.endswith("/LICENSE") and data == license_text for name, data in files.items())
    meta = next(data for name, data in files.items() if name.endswith(("/PKG-INFO", "/METADATA")))
    for line in [b"Author: techytcm", b"License-Expression: MIT", b"License-File: LICENSE"]:
        assert line in meta.splitlines()
    for name, data in files.items():
        assert not re.search(rb"ac_[a-f0-9]{16}\.[A-Za-z0-9_-]{43}", data), name
        assert not any(p in Path(name).parts for p in (".env", ".secrets", ".venv")), name


for folder in [Path("dist"), Path("sdk/python/dist")]:
    wheels = list(folder.glob("*.whl"))
    sources = list(folder.glob("*.tar.gz"))
    assert wheels and sources
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            check({name: archive.read(name) for name in archive.namelist()})
    for source in sources:
        with tarfile.open(source) as tar:
            check(
                {member.name: tar.extractfile(member).read() for member in tar if member.isfile()}
            )
print("Server and SDK license, attribution and credential checks passed")
