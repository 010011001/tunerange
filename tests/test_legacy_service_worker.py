from pathlib import Path

from fastapi.testclient import TestClient

from tunerange.app import create_app
from tunerange.auth import AuthConfig
from tunerange.config import Settings


def test_legacy_worker_is_public_uncached_pass_through(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), AuthConfig())
    with TestClient(app) as client:
        for host in ("singerist.com", "www.singerist.com"):
            r = client.get("/sw.js", headers={"Host": host, "Service-Worker": "script"})
            assert r.status_code == 200
            assert "application/javascript" in r.headers["content-type"]
            assert "no-store" in r.headers["cache-control"]
            assert r.headers["cloudflare-cdn-cache-control"] == "no-store"
            assert r.headers["service-worker-allowed"] == "/"
            assert "self.skipWaiting()" in r.text
            assert "self.clients.claim()" in r.text
            assert 'addEventListener("fetch"' not in r.text
            for operation in ("caches.delete(", "indexedDB.deleteDatabase(", "localStorage.clear(", ".navigate("):
                assert operation not in r.text
            assert client.head("/sw.js", headers={"Host": host}).status_code == 200
        assert "Find your key." in client.get("/").text
