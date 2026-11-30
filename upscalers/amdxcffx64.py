import hashlib
import re
import urllib.request
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse

import requests

from upscalers.common import (
    config,
    create_redist,
    get_local_version,
    log,
    repo_url,
    version_tuple,
)
from upscalers.sfx_range import UnsupportedArchiveError, index_7z_sfx_file

_amd_version_url = f"{repo_url}/version_amd_amdxcffx64.txt"
_proton_version_url = f"{repo_url}/version_proton_amdxcffx64.txt"
_adrenalin_version_url = f"{repo_url}/version_adrenalin_amdxcffx64.txt"

_adrenalin_referer = "https://www.amd.com/en/support/download/drivers.html"
_adrenalin_headers: dict[str, str] = {
    "Referer": _adrenalin_referer,
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Gecko/20100101 Firefox/130.0",
}
_adrenalin_url_template = (
    "https://drivers.amd.com/drivers/"
    "whql-amd-software-adrenalin-edition-{version}-win11-b.exe"
)
_fsr4_version_re = re.compile(rb"\x00(4\.\d+\.\d+)\x00")
_adrenalin_version_re = re.compile(r"edition-([0-9]+\.[0-9]+\.[0-9]+)-minimalsetup")


__amd_dlls: list[dict[str, str]] = [
    {
        "version": "4.0.0",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/67A4D2BC10ad000/amdxcffx64.dll",
    },
    {
        "version": "4.0.1",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/67D435F7d97000/amdxcffx64.dll",
    },
    {
        "version": "4.0.2",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/68840348eb8000/amdxcffx64.dll",
    },
    {
        "version": "4.0.3",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/6930960536b9000/amdxcffx64.dll",
    },
    {
        "version": "4.1.0",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/69A0952A304a000/amdxcffx64.dll",
    },
]


def detect_fsr4_version(dll_data: bytes) -> str | None:
    """Detect the highest FSR4 semantic version string embedded in ``amdxcffx64.dll``."""
    matches = {m.decode("ascii") for m in _fsr4_version_re.findall(dll_data)}
    if not matches:
        return None
    return max(matches, key=version_tuple)


@lru_cache(maxsize=32)
def __dll_download_exists(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=2) as response:
            if response.status == 200:
                log.crit(f"Found reachable URL {url}")
                return True
    except (HTTPError, URLError, ValueError) as e:
        log.crit(f"URL {url} returned {e}")
    return False


@lru_cache(maxsize=1)
def _discover_adrenalin_release() -> tuple[str, str, str] | None:
    """Return ``(adrenalin_version, installer_url, remote_tag)`` for latest WHQL."""
    try:
        page_resp = requests.get(
            _adrenalin_referer,
            headers={"User-Agent": _adrenalin_headers["User-Agent"]},
            timeout=15,
        )
        page_resp.raise_for_status()
    except requests.RequestException as e:
        log.crit(f"Failed to query AMD drivers page: {e}")
        return None

    match = _adrenalin_version_re.search(page_resp.text)
    if not match:
        log.crit("Could not detect latest Adrenalin version from AMD drivers page")
        return None

    adrenalin_ver = match.group(1)
    url = _adrenalin_url_template.format(version=adrenalin_ver)
    try:
        head_resp = requests.head(url, headers=_adrenalin_headers, timeout=15)
        if head_resp.status_code != 200:
            log.crit(f"Adrenalin URL {url} returned HTTP {head_resp.status_code}")
            return None
    except requests.RequestException as e:
        log.crit(f"Failed HEAD request for {url}: {e}")
        return None

    stamp = head_resp.headers.get("last-modified") or head_resp.headers.get("etag", "")
    remote_tag = f"{adrenalin_ver}-{stamp}"
    return adrenalin_ver, url, remote_tag


def check_amd_update() -> tuple[bool, str]:
    remote_version = __amd_dlls[0]["version"]

    for item in __amd_dlls:
        if __dll_download_exists(item["download_url"]):
            resp = requests.head(item["download_url"])
            remote_version = f"{item['version']}-{resp.headers['last-modified']}"

    local_version = get_local_version(_amd_version_url)
    log.crit(f"version amdxcffx64_amd: {local_version=} {remote_version=}")
    if local_version == remote_version:
        return False, remote_version

    return True, remote_version


def check_proton_update() -> tuple[bool, str]:
    remote_version = ""
    src_path = config.paths.sources.joinpath("proton_experimental")
    with src_path.joinpath("version").open("r") as proton_ver_fd:
        remote_version = proton_ver_fd.read().strip().split(" ")[1]

    local_version = get_local_version(_proton_version_url)
    log.crit(f"version amdxcffx64_proton: {local_version=} {remote_version=}")
    if local_version == remote_version:
        return False, remote_version

    return True, remote_version


def check_adrenalin_update() -> tuple[bool, str]:
    release = _discover_adrenalin_release()
    if release is None:
        return False, ""
    _, _, remote_version = release

    local_version = get_local_version(_adrenalin_version_url)
    log.crit(f"version amdxcffx64_adrenalin: {local_version=} {remote_version=}")
    if local_version == remote_version:
        return False, remote_version

    return True, remote_version


def _fetch_published_range_entries() -> list[dict]:
    try:
        resp = requests.get(f"{repo_url}/manifest.json", timeout=10)
        if resp.status_code == 200:
            entries = resp.json().get("fsr_40_drv_range", [])
            if isinstance(entries, list):
                return entries
    except Exception as e:
        log.crit(f"Could not fetch existing fsr_40_drv_range entries: {e}")
    return []


def _adrenalin_url_reachable(url: str) -> bool:
    try:
        resp = requests.head(url, headers=_adrenalin_headers, timeout=10)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def _index_adrenalin_entry(adrenalin_ver: str, url: str) -> dict:
    log.crit(f'Indexing amdxcffx64.dll from Adrenalin "{adrenalin_ver}" ({url})')
    plan = index_7z_sfx_file(url, _adrenalin_headers, "amdxcffx64.dll")
    if plan.extracted_data[:2] != b"MZ":
        raise RuntimeError("Extracted amdxcffx64.dll does not have a valid PE header")

    fsr_version = detect_fsr4_version(plan.extracted_data)
    if not fsr_version:
        raise RuntimeError(
            f"Could not detect FSR4 version in amdxcffx64.dll from Adrenalin {adrenalin_ver}"
        )

    md5_hash = hashlib.md5(plan.extracted_data).hexdigest().upper()
    zip_md5_hash = hashlib.md5(plan.range_data).hexdigest().upper()
    log.crit(
        f"Indexed FSR {fsr_version} from Adrenalin {adrenalin_ver}: "
        f"range={len(plan.range_data)} bytes, dll={len(plan.extracted_data)} bytes, "
        f"md5={md5_hash}"
    )

    return {
        "version": fsr_version,
        "download_url": url,
        "file_description": f"FSR4 Driver DLL (Adrenalin {adrenalin_ver})",
        "file_size": len(plan.extracted_data),
        "zip_file_size": len(plan.range_data),
        "is_dev_file": False,
        "is_bundle": False,
        "md5_hash": md5_hash,
        "zip_md5_hash": zip_md5_hash,
        "http_headers": {"Referer": _adrenalin_referer},
        "range_extract": {
            "format": "7z_lzma2",
            "ranges": plan.ranges,
            "skip_bytes": plan.skip_bytes,
            "filters": plan.filters,
        },
    }


def _package_adrenalin_ranges() -> list[dict]:
    existing_by_version: dict[str, dict] = {}
    for entry in _fetch_published_range_entries():
        url = entry.get("download_url", "")
        if url and _adrenalin_url_reachable(url):
            existing_by_version[entry["version"]] = entry

    release = _discover_adrenalin_release()
    if release is not None:
        adrenalin_ver, url, remote_tag = release
        needs_update, _ = check_adrenalin_update()
        already_indexed = any(
            e.get("download_url") == url for e in existing_by_version.values()
        )
        indexed_ok = True
        if needs_update or not already_indexed:
            try:
                entry = _index_adrenalin_entry(adrenalin_ver, url)
                existing_by_version[entry["version"]] = entry
            except (
                UnsupportedArchiveError,
                RuntimeError,
                FileNotFoundError,
                HTTPError,
                URLError,
                requests.RequestException,
            ) as e:
                log.crit(f"Failed to index Adrenalin {adrenalin_ver}: {e}")
                indexed_ok = False
        else:
            log.crit(f"Reusing cached range index for Adrenalin {adrenalin_ver}")

        if indexed_ok:
            adrenalin_version_file = config.paths.assets.joinpath(
                Path(unquote(urlparse(_adrenalin_version_url).path)).name
            )
            with adrenalin_version_file.open("w") as out_ver_fd:
                out_ver_fd.write(remote_tag)

    return sorted(
        existing_by_version.values(),
        key=lambda e: version_tuple(e["version"]),
    )


def package() -> dict:
    group_entries = []

    amd_version = __amd_dlls[0]["version"]
    for item in __amd_dlls:
        if __dll_download_exists(item["download_url"]):
            log.crit(f'Downloading version "{item["version"]}"')

            resp = requests.get(item["download_url"])
            entry = create_redist(
                resp.content, "amdxcffx64", item["version"], "FSR4 Driver DLL"
            )
            amd_version = f"{item['version']}-{resp.headers['last-modified']}"
            group_entries.append(entry)

    amd_version_file = config.paths.assets.joinpath(
        Path(unquote(urlparse(_amd_version_url).path)).name
    )
    with amd_version_file.open("w") as out_ver_fd:
        out_ver_fd.write(amd_version)

    # set in workflow
    src_path = config.paths.sources.joinpath("proton_experimental")

    in_file = src_path.joinpath("contrib", "amdxcffx64.dll")
    with in_file.open("rb") as in_file_fd:
        proton_dll = in_file_fd.read()
    version = detect_fsr4_version(proton_dll) or "4.1.1"
    entry = create_redist(proton_dll, "amdxcffx64", version, "FSR4 Driver DLL")
    group_entries.append(entry)

    with src_path.joinpath("version").open("r") as proton_ver_fd:
        proton_version = proton_ver_fd.read().strip().split(" ")[1]

    proton_version_file = config.paths.assets.joinpath(
        Path(unquote(urlparse(_proton_version_url).path)).name
    )
    with proton_version_file.open("w") as out_ver_fd:
        out_ver_fd.write(proton_version)

    range_entries = _package_adrenalin_ranges()

    return {
        "fsr_40_drv": group_entries,
        "fsr_40_drv_range": range_entries,
    }


if __name__ == "__main__":
    from pprint import pprint

    amd_update = check_amd_update()
    pprint(amd_update)

    proton_update = check_proton_update()
    pprint(proton_update)

    adrenalin_update = check_adrenalin_update()
    pprint(adrenalin_update)

    entries = package()
    pprint(entries)


__all__ = [
    "check_adrenalin_update",
    "check_amd_update",
    "check_proton_update",
    "detect_fsr4_version",
    "package",
]
