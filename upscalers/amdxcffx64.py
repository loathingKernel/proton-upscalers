import multiprocessing
import subprocess
import urllib.request
from concurrent.futures.thread import ThreadPoolExecutor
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
    user_agent,
)

_amd_version_url = f"{repo_url}/version_amd_amdxcffx64.txt"
_proton_version_url = f"{repo_url}/version_proton_amdxcffx64.txt"


__amd_dlls: list[dict[str, str]] = [
    {
        "version": "4.0.0",
        "referer_url": "",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/67A4D2BC10ad000/amdxcffx64.dll",
        "archived_path": "",
    },
    {
        "version": "4.0.1",
        "referer_url": "",
        "download_url": "https://download.amd.com/dir/bin/amdxcffx64.dll/67D435F7d97000/amdxcffx64.dll",
        "archived_path": "",
    },
    {
        "version": "4.0.2",
        "referer_url": "https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-25-9-1.html",
        "download_url": "https://drivers.amd.com/drivers/whql-amd-software-adrenalin-edition-25.9.1-win10-win11-sep-rdna.exe",
        "archived_path": "Packages/Drivers/Display/WT6A_INF/B418564/amdxcffx64.dll",
    },
    {
        "version": "4.0.3",
        "referer_url": "https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-25-12-1.html",
        "download_url": "https://drivers.amd.com/drivers/whql-amd-software-adrenalin-edition-25.12.1-win11-c.exe",
        "archived_path": "Packages/Drivers/Display/WT6A_INF/B025541/amdxcffx64.dll",
    },
    {
        "version": "4.1.0",
        "referer_url": "https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-26-3-1.html",
        "download_url": "https://drivers.amd.com/drivers/whql-amd-software-adrenalin-edition-26.3.1-win11-c.exe",
        "archived_path": "Packages/Drivers/Display/WT6A_INF/B025836/amdxcffx64.dll",
    },
    # Use Proton's 4.1.1
    # {
    #     "version": "4.1.1",
    #     "referer_url": "https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-26-9-2.html",
    #     "download_url": "https://drivers.amd.com/drivers/whql-amd-software-adrenalin-edition-26.9.2-win11-c.exe",
    #     "archived_path": "Packages/Drivers/Display/WT6A_INF/B026564/amdxcffx64.dll",
    # },
    {
        "version": "4.1.2",
        "referer_url": "https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-26-10-1.html",
        "download_url": "https://drivers.amd.com/drivers/whql-amd-software-adrenalin-edition-26.10.1-win11-c.exe",
        "archived_path": "Packages/Drivers/Display/WT6A_INF/B026676/amdxcffx64.dll",
    },
]

def _headers(referer_url: str) -> dict:
    headers = {
        "User-Agent": user_agent,
    }
    if referer_url:
        headers.update({"referer": referer_url})
    return headers


def __dll_download_exists(item: dict) -> bool:
    download = item["download_url"]
    referer = item["referer_url"]
    try:
        req = urllib.request.Request(download, method="HEAD", headers=_headers(referer))
        with urllib.request.urlopen(req, timeout=2) as response:
            if response.status == 200:
                log.crit(f"Found reachable URL {download}")
                return True
    except (HTTPError, URLError, ValueError) as e:
        log.crit(f"URL {download} returned {e}")
    return False


def check_amd_update() -> tuple[bool, str]:
    remote_version = __amd_dlls[0]["version"]

    for item in __amd_dlls:
        if __dll_download_exists(item):
            resp = requests.head(item["download_url"], headers=_headers(item["referer_url"]))
            remote_version = f"{item['version']}-{resp.headers['last-modified']}"

    local_version = get_local_version(_amd_version_url)
    log.crit(f"version amdxcffx64_amd: {local_version=} {remote_version=}")
    if local_version == remote_version:
        return False, remote_version

    return True, remote_version


def check_proton_update() -> tuple[bool, str]:
    return False, "0.0.0"


def _package(item: dict) -> tuple[str, dict]:
    log.crit(f'Downloading version "{item["version"]}"')
    resp = requests.get(item["download_url"], headers=_headers(item["referer_url"]))
    src_path = config.paths.sources.joinpath(item["version"])
    src_path.mkdir(parents=True, exist_ok=True)
    if not item["archived_path"]:
        out_file = src_path.joinpath("amdxcffx64.dll")
        with out_file.open("wb") as out_fd:
            out_fd.write(resp.content)
    else:
        out_file = src_path.joinpath(Path(unquote(urlparse(item["download_url"]).path)).name)
        with out_file.open("wb") as out_fd:
            out_fd.write(resp.content)
        _ = subprocess.call(
            ["7z", "e", "-y", f"-o{src_path!s}", str(out_file), item["archived_path"]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out_file.unlink(missing_ok=True)
    in_file = src_path.joinpath("amdxcffx64.dll")
    with in_file.open("rb") as in_file_fd:
        data = in_file_fd.read()
    entry = create_redist(
        data, "amdxcffx64", item["version"], "FSR4 Driver DLL"
    )
    amd_version = f"{item['version']}-{resp.headers['last-modified']}"
    return amd_version, entry


def package() -> dict:
    group_entries = []

    amd_version = __amd_dlls[0]["version"]

    dlls = (item for item in __amd_dlls if __dll_download_exists(item))
    pool = ThreadPoolExecutor(multiprocessing.cpu_count())
    with pool as executor:
        for result in executor.map(_package, dlls):
            amd_version, entry = result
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
        entry = create_redist(
            in_file_fd.read(), "amdxcffx64", "4.1.1", "FSR4 Driver DLL"
        )
    group_entries.append(entry)

    with src_path.joinpath("version").open("r") as proton_ver_fd:
        proton_version = proton_ver_fd.read().strip().split(" ")[1]

    proton_version_file = config.paths.assets.joinpath(
        Path(unquote(urlparse(_proton_version_url).path)).name
    )
    with proton_version_file.open("w") as out_ver_fd:
        out_ver_fd.write(proton_version)

    group_entries = sorted(group_entries, key=lambda x: x["version"])

    return {"fsr_40_drv": group_entries}


if __name__ == "__main__":
    from pprint import pprint

    _amd_update = check_amd_update()
    pprint(_amd_update)

    _proton_update = check_proton_update()
    pprint(_proton_update)

    _entries = package()
    pprint(_entries)


__all__ = ["check_amd_update", "check_proton_update", "package"]
