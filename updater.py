"""Descarga e instalación de versiones publicadas en GitHub."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION = "1.1.0"
REPOSITORY = "carlestarazonacaudet-ux/simulador-procesos-industriales-machine-expert"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases/latest"
ASSET_NAME = "MachineExpertPLC.exe"
MAX_SIZE = 100 * 1024 * 1024
DOWNLOAD_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
                  "objects.githubusercontent.com"}


class GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in DOWNLOAD_HOSTS:
            raise ValueError("GitHub devolvió una redirección fuera de los servidores esperados.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class Release:
    tag: str
    notes: str
    url: str
    digest: str
    size: int


def version_tuple(tag):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    if not match:
        raise ValueError("La versión publicada debe usar el formato v1.2.3.")
    return tuple(map(int, match.groups()))


def latest_release():
    request = Request(f"https://api.github.com/repos/{REPOSITORY}/releases/latest",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": f"MachineExpertPLC/{VERSION}"})
    with build_opener(GitHubRedirects()).open(request, timeout=12) as response:
        data = json.loads(response.read(2 * 1024 * 1024))
    tag = data["tag_name"]
    if version_tuple(tag) <= version_tuple(VERSION):
        return None
    expected = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{ASSET_NAME}"
    for asset in data["assets"]:
        if asset["name"] != ASSET_NAME or asset.get("browser_download_url") != expected:
            continue
        digest = asset.get("digest") or ""
        size = asset.get("size")
        if re.fullmatch(r"sha256:[a-f0-9]{64}", digest) and type(size) is int and 0 < size <= MAX_SIZE:
            return Release(tag, data.get("body") or "", expected, digest[7:], size)
    raise ValueError("La versión publicada no contiene un ejecutable con SHA-256 verificable.")


def download_release(release):
    digest = hashlib.sha256()
    size = 0
    with tempfile.NamedTemporaryFile(prefix="machineexpert-update-", suffix=".exe", delete=False) as file:
        path = Path(file.name)
    try:
        request = Request(release.url, headers={"User-Agent": f"MachineExpertPLC/{VERSION}"})
        with build_opener(GitHubRedirects()).open(request, timeout=30) as response, path.open("wb") as file:
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                if size > release.size:
                    raise ValueError("La descarga supera el tamaño publicado.")
                digest.update(chunk)
                file.write(chunk)
        if size != release.size or digest.hexdigest() != release.digest:
            raise ValueError("El ejecutable descargado no coincide con el publicado en GitHub.")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


INSTALL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$target = $env:MACHINEEXPERT_UPDATE_TARGET
$download = $env:MACHINEEXPERT_UPDATE_DOWNLOAD
$temporary = $null
try {
    $running = Get-Process -Id ([int]$env:MACHINEEXPERT_UPDATE_PID) -ErrorAction SilentlyContinue
    if ($running) { Wait-Process -InputObject $running -Timeout 45 }
    $temporary = [IO.Path]::Combine([IO.Path]::GetDirectoryName($target),
        '.machineexpert-' + [guid]::NewGuid().ToString('N') + '.exe')
    [IO.File]::Copy($download, $temporary)
    $stream = [IO.File]::OpenRead($temporary)
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try { $hash = [BitConverter]::ToString($sha256.ComputeHash($stream)).Replace('-', '') }
    finally { $stream.Dispose(); $sha256.Dispose() }
    if ($hash -ne $env:MACHINEEXPERT_UPDATE_HASH) { throw 'El SHA-256 del archivo no coincide.' }
    Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security')
    $current = Get-AuthenticodeSignature -LiteralPath $target
    $new = Get-AuthenticodeSignature -LiteralPath $temporary
    if ($new.Status -ne 'NotSigned' -and $new.Status -ne 'Valid') {
        throw 'La firma de la nueva versión no es válida.'
    }
    if ($current.Status -eq 'Valid' -and ($new.Status -ne 'Valid' -or
        $new.SignerCertificate.Subject -ne $current.SignerCertificate.Subject)) {
        throw 'La nueva versión no está firmada por el mismo editor.'
    }
    for ($attempt = 0; ; $attempt++) {
        try { [IO.File]::Replace($temporary, $target, [NullString]::Value); break }
        catch [IO.IOException] {
            if ($attempt -ge 20) { throw }
            Start-Sleep -Milliseconds 250
        }
    }
    Start-Process -FilePath $target
} catch {
    Add-Type -AssemblyName System.Windows.Forms
    [void][Windows.Forms.MessageBox]::Show($_.Exception.Message, 'Actualización de MachineExpertPLC')
} finally {
    if ($temporary -and [IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    if ([IO.File]::Exists($download)) { [IO.File]::Delete($download) }
}
"""


def can_install():
    return sys.platform == "win32" and getattr(sys, "frozen", False)


def install_after_exit(path, release):
    executable = Path(sys.executable).resolve()
    with tempfile.NamedTemporaryFile(dir=executable.parent, prefix=".machineexpert-"):
        pass
    env = dict(os.environ, MACHINEEXPERT_UPDATE_TARGET=str(executable),
               MACHINEEXPERT_UPDATE_DOWNLOAD=str(path), MACHINEEXPERT_UPDATE_HASH=release.digest,
               MACHINEEXPERT_UPDATE_PID=str(os.getpid()), PYINSTALLER_RESET_ENVIRONMENT="1")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen([str(powershell), "-NoProfile", "-NonInteractive", "-Command", INSTALL_SCRIPT],
                     env=env, creationflags=subprocess.CREATE_NO_WINDOW)
