"""Mirror complete stable desktop releases from Peakron's public catalog."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from datetime import date

import yaml

ROOT = "https://downloads.peakron.net/desktop/stable"
REPO = "Peakron/downloads"
PLATFORMS = {
    "macos-arm64": ("darwin-arm64", "arm64.dmg"),
    "windows-x64": ("win32-x64", "x64.exe"),
    "linux-x64": ("linux-x64", "amd64.deb"),
}
CHECKSUMS = "SHA256SUMS.txt"
MARK = "<!-- peakron-stable-sync -->"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def version_key(version):
    require(re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version, re.ASCII),
            "Expected a stable version")
    return tuple(map(int, version.split(".")))


def fetch(url, path=None):
    args = ["curl", "--fail", "--silent", "--show-error", "--retry", "2",
            "--max-time", "480", "--proto", "=https", "--max-filesize",
            "2000000000" if path else "1048576"]
    if path:
        args.extend(["--http1.1", "--retry-all-errors", "-o", str(path)])
    return subprocess.check_output([*args, url])


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


def api(path, *args):
    return json.loads(gh("api", f"repos/{REPO}/{path}", *args))


def catalog():
    raw = json.loads(fetch(f"{ROOT}/releases.json"))
    rows = raw["releases"]
    require(raw["schema"] == 1 and len(rows) == len(PLATFORMS), "Incomplete desktop catalog")
    builds = {row["id"]: row for row in rows}
    require(builds.keys() == PLATFORMS.keys(), "Platform mismatch")
    version = builds["windows-x64"]["version"]
    version_key(version)
    assets = {}
    for key, (folder, suffix) in PLATFORMS.items():
        row = builds[key]
        name = f"Peakron-{version}-{suffix}"
        require(row["version"] == version and row["url"] == f"{ROOT}/{folder}/{name}",
                f"Mixed versions or unexpected URL for {key}")
        require(re.fullmatch("[a-f0-9]{64}", row["sha256"]), f"Invalid digest for {key}")
        assets[name] = row
    return version, assets


def notes(version, assets):
    feed = yaml.safe_load(fetch(f"{ROOT}/win32-x64/latest.yml"))
    require(feed["version"] == version and feed["path"] == f"Peakron-{version}-x64.exe",
            "Update feed has not caught up with the catalog")
    text = feed["releaseNotes"]
    require(isinstance(text, str) and 0 < len(text.strip()) <= 16384, "Invalid release notes")
    published = max(date.fromisoformat(row["publishedAt"]) for row in assets.values())
    # The desktop updater publishes plain text, not Markdown.
    bullets = "\n".join("- " + re.sub(r"([\\*_#<>\[\]\x60~@])", r"\\\1", line.strip())
                        for line in text.splitlines() if line.strip())
    return (f"{MARK}\nReleased on {published}.\n\n### What's changed\n\n{bullets}\n\n"
            "[Download Peakron](https://peakron.net/downloads?utm_source=github"
            "&utm_medium=referral&utm_campaign=peakron_desktop&utm_content=release)\n")


def expected(assets, folder):
    hashes = {name: row["sha256"] for name, row in assets.items()}
    data = "".join(f"{digest}  {name}\n" for name, digest in hashes.items()).encode()
    (folder / CHECKSUMS).write_bytes(data)
    hashes[CHECKSUMS] = hashlib.sha256(data).hexdigest()
    return hashes


def missing(release, hashes):
    existing = set()
    for item in release["assets"]:
        name = item["name"]
        if name in hashes:
            require(item["state"] == "uploaded" and item["digest"] == "sha256:" + hashes[name],
                    f"Conflicting asset: {name}. No overwrite allowed.")
            existing.add(name)
    return [name for name in hashes if name not in existing]


def sync(folder, publish):
    version, assets = catalog()
    tag = "v" + version
    hashes = expected(assets, folder)
    latest = api("releases/latest")
    require(version_key(version) >= version_key(latest["tag_name"].removeprefix("v")),
            "Catalog is older than the latest GitHub release")
    if latest["tag_name"] == tag:
        require(not missing(latest, hashes), "Public release incomplete. Inspect it manually.")
        print(tag, "already published. All four GitHub digests match the catalog.")
        if publish:
            return
    body = notes(version, assets)
    if not publish and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        return
    for name, row in assets.items():
        path = folder / name
        fetch(row["url"], path)
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == hashes[name],
                    f"Checksum mismatch: {name}")
        print("Verified", name)
    if not publish:
        return

    require(catalog() == (version, assets), "Catalog changed during download")
    releases = api("releases?per_page=100")
    draft = next((r for r in releases if r["tag_name"] == tag), None)
    if draft:
        require(draft["draft"] and draft["body"] == body and not draft["prerelease"]
                and draft["author"]["login"] == "github-actions[bot]",
                "Existing release or unrelated draft. Inspect manually.")
    else:
        draft = api("releases", "-X", "POST", "-f", f"tag_name={tag}", "-f",
                    f"name=Peakron {version}", "-f", f"body={body}", "-F", "draft=true",
                    "-f", "target_commitish=main")
    endpoint = f"releases/{draft['id']}"
    for name in missing(draft, hashes):
        gh("release", "upload", tag, str(folder / name), "--repo", REPO)
    uploaded = api(endpoint)
    require(uploaded["draft"] and uploaded["body"] == body and len(uploaded["assets"]) == 4
            and not missing(uploaded, hashes), "Unexpected draft contents")
    require(catalog() == (version, assets) and api("releases/latest")["id"] == latest["id"],
            "A newer release appeared during upload")
    release = api(endpoint, "-X", "PATCH", "-F", "draft=false", "-f", "make_latest=true")
    require(not release["draft"] and api("releases/latest")["id"] == draft["id"],
            "Check the published release")
    print("Published", release["html_url"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--publish", action="store_true")
    options = parser.parse_args()
    if options.publish:
        require(os.environ.get("GITHUB_REPOSITORY") == REPO and
                os.environ.get("GITHUB_REF") == "refs/heads/main", "Only main may publish")
    with TemporaryDirectory() as temp:
        sync(Path(temp), options.publish)
