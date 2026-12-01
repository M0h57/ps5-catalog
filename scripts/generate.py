#!/usr/bin/env python3
"""Generate a personal catalog from public GitHub releases."""
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
TOKEN = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
MAX_BYTES = 128 * 1024 * 1024

def parse_line(line):
    parts = [p.strip() for p in line.split("|")]
    if len(parts) > 3 or not parts[0]:
        raise ValueError("Use URL | filename-glob | prerelease (optional)")
    channel = parts[2].lower() if len(parts) == 3 else "stable"
    if channel not in ("stable", "prerelease"):
        raise ValueError("Channel must be stable or prerelease")
    u = urlsplit(parts[0])
    p = [unquote(s) for s in u.path.strip("/").split("/")]
    if u.scheme != "https" or u.netloc.lower() != "github.com" or len(p) < 2:
        raise ValueError("Use https://github.com/OWNER/REPO")
    owner, repo = p[:2]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", s) and s not in (".", "..") for s in (owner, repo)):
        raise ValueError("Invalid repository name")
    tail = p[2:]
    selector = parts[1] if len(parts) >= 2 else ""
    if tail and tail not in (["releases"], ["releases", "latest"]):
        if len(tail) >= 3 and tail[:2] == ["releases", "tag"]:
            pass
        elif len(tail) >= 4 and tail[:2] == ["releases", "download"] or len(tail) == 4 and tail[:3] == ["releases", "latest", "download"]:
            selector = selector or tail[-1]
        else:
            raise ValueError("Use repository, release page or release asset URL")
    if "/" in selector or "\\" in selector:
        raise ValueError("Selector must be a filename or glob")
    base = re.sub(r"[^a-z0-9-]+", "-", f"{owner}-{repo}".lower()).strip("-")
    identity = f"{owner.lower()}/{repo.lower()}|{selector.lower()}"
    pid = f"{base[:52]}-{hashlib.sha256(identity.encode()).hexdigest()[:10]}"
    return owner, repo, selector, pid, channel

def api(path):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "personal-ps5-catalog"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    with urlopen(Request("https://api.github.com" + path, headers=headers), timeout=45) as response:
        return json.load(response)

def select_asset(assets, selector):
    eligible = [a for a in assets if a.get("state") == "uploaded" and a.get("name", "").lower().endswith(".elf") and int(a.get("size", 0)) > 0]
    if selector:
        eligible = [a for a in eligible if fnmatch.fnmatchcase(a["name"].lower(), selector.lower())]
    if len(eligible) != 1:
        raise ValueError("Expected exactly one matching ELF; available assets: " + ", ".join(a["name"] for a in assets) + ". Add or refine | filename-glob.")
    return eligible[0]

def checksum(asset):
    url = asset["browser_download_url"]
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc.lower() != "github.com":
        raise ValueError("Unexpected download host")
    size = int(asset["size"])
    if size > MAX_BYTES:
        raise ValueError("ELF exceeds 128 MiB limit")
    digest = asset.get("digest") or ""
    if re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        return digest.split(":", 1)[1].lower()
    h = hashlib.sha256()
    count = 0
    with urlopen(Request(url, headers={"User-Agent": "personal-ps5-catalog"}), timeout=90) as response:
        first = response.read(4)
        if first != b"\x7fELF":
            raise ValueError("Download does not have an ELF header")
        h.update(first)
        count = len(first)
        while chunk := response.read(1024 * 1024):
            count += len(chunk)
            if count > MAX_BYTES:
                raise ValueError("Download exceeded size limit")
            h.update(chunk)
    if count != size:
        raise ValueError("Download size does not match metadata")
    return h.hexdigest()

def build_entry(owner, repo, selector, pid, channel="stable"):
    if channel == "prerelease":
        releases = api(f"/repos/{owner}/{repo}/releases?per_page=100")
        published = [r for r in releases if not r.get("draft") and r.get("published_at")]
        if not published:
            raise ValueError("No published releases")
        release = max(published, key=lambda r: (r["published_at"], r.get("id", 0)))
    else:
        release = api(f"/repos/{owner}/{repo}/releases/latest")
        if release.get("draft") or release.get("prerelease"):
            raise ValueError("Latest release is not stable")
    asset = select_asset(release.get("assets", []), selector)
    tag = release.get("tag_name")
    if not tag:
        raise ValueError("Missing version tag")
    return {"id": pid, "name": repo + (f" ({selector})" if selector else ""),
            "filename": asset["name"], "url": asset["browser_download_url"],
            "description": f"GitHub release from {owner}/{repo}. Check firmware compatibility before installing.",
            "version": tag, "category": "My GitHub Payloads", "checksum": checksum(asset),
            "source": f"https://github.com/{owner}/{repo}"}

def main():
    catalog = ROOT / "payloads.json"
    old = json.loads(catalog.read_text(encoding="utf-8")) if catalog.exists() else {"payloads": []}
    previous = {entry["id"]: entry for entry in old["payloads"]}
    configs = []
    for i, line in enumerate((ROOT / "urls.txt").read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if line and not line.startswith("#"):
            try:
                configs.append(parse_line(line))
            except ValueError as exc:
                raise ValueError(f"urls.txt line {i}: {exc}") from exc
    entries, messages, seen = [], [], set()
    for owner, repo, selector, pid, channel in configs:
        if pid in seen:
            continue
        seen.add(pid)
        try:
            entry = build_entry(owner, repo, selector, pid, channel)
            entries.append(entry)
            messages.append(f'OK: {owner}/{repo} -> {entry["filename"]} ({entry["version"]})')
        except Exception as exc:
            if pid in previous:
                entries.append(previous[pid])
                messages.append(f"WARNING: {owner}/{repo}: {exc}; kept previous entry")
            else:
                messages.append(f"WARNING: {owner}/{repo}: {exc}; not added")
    out = {"name": "My PS5 Payloads", "payloads": entries}
    temp = catalog.with_suffix(".tmp")
    temp.write_text(json.dumps(out, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    temp.replace(catalog)
    report = "\n".join(messages) or "No URLs configured."
    print(report)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Catalog generation\n\n" + report + "\n")

if __name__ == "__main__":
    main()
