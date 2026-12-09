"""Fetch new dashboard builds from GitHub, so the development PC can publish from anywhere.

The development PC (tool/publish_update.py in jcoms_health_dash) attaches the release zip
dashboard-<version>.zip and its signature dashboard-<version>.zip.sig to a GitHub release of the public
repository. The hub asks GitHub for the
latest release every few minutes; when that release changed since the hub last looked, it downloads
the zip, checks its signature and contents like an upload (dashboard_store.save) and offers it to the
dashboards of the LAN.
Only outgoing HTTPS from the hub PC is needed; nothing has to reach the hospital network from outside.

A build uploaded over the LAN (POST /api/dashboard) stays the latest until GitHub gets a new release.
"""

import hashlib
import json
import re
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import dashboard_store

API = "https://api.github.com"
ASSET = re.compile(r"^dashboard-([A-Za-z0-9][A-Za-z0-9._+-]{0,39})\.zip$")
STATE = "github.json"                      # the release the hub took last: {"id", "version"}


class GithubFeed:
    def __init__(self, directory, repo, interval=300, api=API, log=print):
        self.directory = Path(directory)
        self.repo = repo
        self.interval = interval
        self.api = api.rstrip("/")
        self.log = log
        self.last_error = None

    def _get(self, url, limit, accept="application/vnd.github+json"):
        req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "MedicalRadar-hub"})
        with urllib.request.urlopen(req, timeout=60) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"larger than {limit} bytes: {url}")
        return data

    def _state(self):
        try:
            return json.loads((self.directory / STATE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def check(self):
        """Take the latest GitHub release if it is new; answer its version or None."""
        release = json.loads(self._get(f"{self.api}/repos/{self.repo}/releases/latest", 1 << 20))
        assets = [a for a in release.get("assets", []) if ASSET.match(a.get("name", ""))]
        if not assets:
            return None
        asset = assets[0]
        version = ASSET.match(asset["name"]).group(1)
        if self._state().get("id") == release.get("id"):
            return None
        if asset.get("size", 0) > dashboard_store.LIMIT:
            raise ValueError(f"{asset['name']} is larger than {dashboard_store.LIMIT} bytes")
        data = self._get(asset["browser_download_url"], dashboard_store.LIMIT, "application/octet-stream")
        digest = asset.get("digest") or ""
        if digest.startswith("sha256:") and hashlib.sha256(data).hexdigest() != digest[7:].lower():
            raise ValueError(f"{asset['name']}: SHA-256 differs from GitHub's")
        sigs = [a for a in release.get("assets", []) if a.get("name") == asset["name"] + ".sig"]
        if not sigs:
            raise ValueError(f"{asset['name']}.sig missing in the release: builds must be signed")
        signature = self._get(sigs[0]["browser_download_url"], 4096, "application/octet-stream").decode("ascii", "replace")
        dashboard_store.check_signature(data, signature.strip())
        inside = dashboard_store.version_of(data)
        if inside != version:
            raise ValueError(f"{asset['name']} holds version {inside}")
        note = (release.get("body") or release.get("name") or "").strip().splitlines()
        dashboard_store.save(self.directory, data, note[0] if note else "", signature.strip())
        tmp = self.directory / (STATE + ".part")
        tmp.write_text(json.dumps({"id": release.get("id"), "version": version}), encoding="utf-8")
        tmp.replace(self.directory / STATE)
        return version

    def run(self):
        while True:
            try:
                version = self.check()
                if version:
                    self.log(f"{datetime.now():%H:%M:%S} dashboard build {version} from GitHub {self.repo}")
                self.last_error = None
            except Exception as error:  # noqa: BLE001 - offline or GitHub refused: try again later
                text = f"{type(error).__name__}: {error}"
                if text != self.last_error:
                    self.log(f"{datetime.now():%H:%M:%S} dashboard feed: {text}")
                self.last_error = text
            time.sleep(self.interval)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="dashboard-feed").start()
        return self
