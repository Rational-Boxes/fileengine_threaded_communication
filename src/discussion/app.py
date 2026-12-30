# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""FastAPI application factory for the discussion service.

The HTTP/WebSocket surface is in ``api.py`` (one explicit APIRouter); ``build_app``
wires shared services onto ``app.state`` and includes it:

  state.config            Config
  state.token_store       TokenStore (bearer tokens)
  state.bridge_verifier   BridgeTokenVerifier (accept http_bridge tokens)

``build_app`` stays pure (no .env side effects) so tests are hermetic; ``create_app``
loads ``./.env`` first for real launches.
"""
from __future__ import annotations

import logging

from fastapi import FastAPI

from . import __version__, audit
from .activity_store import ActivityStore
from .api import router
from .bridge_auth import BridgeTokenVerifier
from .config import Config
from .dashboard_api import router as dashboard_router
from .digest import DigestSender
from .digest_api import router as digest_router
from .digest_store import DigestStore
from .directory import Directory
from .embeddings import build_embedder
from .events import EventPublisher
from .indexing import Indexer
from .live import LiveHub
from .live_api import router as live_router
from .mailer import SmtpMailer
from .notifications import NotificationStore
from .permissions import Permissions
from .reviews_api import router as reviews_router
from .reviews_store import ReviewStore
from .search import Searcher
from .search_api import router as search_router
from .store import ThreadStore
from .threads_api import router as threads_router
from .token_store import TokenStore
from .vectorstore import ChunkStore

log = logging.getLogger("discussion.app")


def build_app(config: Config | None = None, *, token_store: TokenStore | None = None,
              store: ThreadStore | None = None, permissions: Permissions | None = None,
              directory: Directory | None = None, events: EventPublisher | None = None,
              notifications: NotificationStore | None = None,
              reviews: ReviewStore | None = None, indexer: Indexer | None = None,
              searcher: Searcher | None = None, activity: ActivityStore | None = None,
              live: LiveHub | None = None, digest_store: DigestStore | None = None,
              digest_sender: DigestSender | None = None) -> FastAPI:
    config = config or Config()
    audit.configure(config.audit_log_file)
    app = FastAPI(title="discussion", version=__version__)
    # A 422 that can always be serialised: the default handler echoed NaN /
    # surrogates / deep input back and turned the 422 into a 500 (BUG-D6).
    from .validation import install_validation_handler
    install_validation_handler(app)

    # Capture the caller's IP into a request-scoped contextvar so per-user core
    # calls forward it (core audit source_addr). Trusted-proxy aware (§3): honors
    # FILEENGINE_TRUSTED_PROXIES exactly like the C++ bridges.
    from .core_client import request_source_addr
    from .netutil import client_ip_from_request

    @app.middleware("http")
    async def _capture_client_ip(request, call_next):
        token = request_source_addr.set(client_ip_from_request(request))
        try:
            return await call_next(request)
        finally:
            request_source_addr.reset(token)

    # Route-scoped IP allowlist for the unauthenticated monitoring endpoints
    # (security review L2). Endpoints already bind loopback; when
    # FILEENGINE_MONITORING_ALLOW_IPS is set (comma-separated client IPs), a
    # monitoring request from a non-listed address is refused with 403.
    import os as _os
    from fastapi.responses import JSONResponse as _JSONResponse
    _monitor_allow = {ip.strip() for ip in
                      _os.environ.get("FILEENGINE_MONITORING_ALLOW_IPS", "").split(",") if ip.strip()}

    @app.middleware("http")
    async def _guard_monitoring(request, call_next):
        if _monitor_allow and request.url.path in {"/healthz", "/readyz", "/poolz", "/metrics"}:
            client = request.client.host if request.client else ""
            if client not in _monitor_allow:
                return _JSONResponse({"error": "forbidden"}, status_code=403)
        return await call_next(request)

    # Browser CORS for a SPA on another origin (off unless DISC_CORS_ORIGINS set).
    # Explicit origins (never "*") so credentialed bearer + X-Tenant requests work.
    if config.cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.state.config = config
    app.state.token_store = token_store or TokenStore(ttl_seconds=config.token_ttl)
    app.state.bridge_verifier = BridgeTokenVerifier(
        config.bridge_url, config.bridge_introspect_ttl, jwt_secret=config.jwt_secret)
    # Threads/comments (M1) + mentions/reviews/moderation (M2). Constructing these
    # is cheap and side-effect free (no DB/gRPC/Redis until a call is made).
    app.state.store = store or ThreadStore(config)
    app.state.permissions = permissions or Permissions(config)
    app.state.directory = directory or Directory(config)
    app.state.events = events or EventPublisher(config)
    app.state.notifications = notifications or NotificationStore(config)
    app.state.reviews = reviews or ReviewStore(config)
    # Indexing & RAG (M3): shared embedder + comment_chunks store.
    _embedder = build_embedder(config)
    _chunks = ChunkStore(config)
    app.state.indexer = indexer or Indexer(_embedder, _chunks)
    app.state.searcher = searcher or Searcher(_embedder, _chunks, app.state.permissions)
    # Dashboard feeds (M4a): the activity projection (populated by the consumer worker).
    app.state.activity = activity or ActivityStore(config)
    # Live comment sync + presence (M4b, §10h): in-process hub (cross-replica bridge
    # wired separately). Shares the cached permission checker for per-push ACL re-checks.
    app.state.live = live or LiveHub(config, app.state.permissions)
    # Email digest (M6): subscription store + on-demand sender (the hourly cron
    # sender runs as a separate `discuss-digest` process; this powers /me/digest).
    app.state.digest_store = digest_store or DigestStore(config)
    app.state.digest_sender = digest_sender or DigestSender(
        config, digest_store=app.state.digest_store, notifications=app.state.notifications,
        activity=app.state.activity, permissions=app.state.permissions,
        directory=app.state.directory, mailer=SmtpMailer(config))

    app.include_router(router)
    app.include_router(threads_router)
    app.include_router(reviews_router)
    app.include_router(search_router)
    app.include_router(dashboard_router)
    app.include_router(live_router)
    app.include_router(digest_router)
    # Prometheus scrape endpoint, guarded by the same allowlist as the other
    # monitoring routes. Reports process and per-thread state so a stuck or
    # leaking service is visible to the same scraper that watches the core.
    from . import metrics as _fe_metrics
    from . import usage_record as _usage
    _fe_metrics.install(app, "discussion", [_usage.metrics_collector],
                        {"version": str(__version__)})

    return app


def create_app() -> FastAPI:
    """ASGI factory that loads ``./.env`` then builds the app — for launching via
    ``uvicorn discussion.app:create_app --factory`` or the ``discussion`` script."""
    from .config import load_dotenv
    load_dotenv()
    config = Config()
    # One row per embedding call in public.llm_usage (§5.3). Here, not in
    # build_app, so tests stay hermetic; this process owns the retention pass.
    from . import usage_record
    usage_record.install(config, retention=True)
    return build_app(config)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    app = create_app()
    cfg = app.state.config
    log.info("discussion %s — http=%s:%s core=%s", __version__, cfg.http_host, cfg.http_port,
             cfg.grpc_address)
    uvicorn.run(app, host=cfg.http_host, port=cfg.http_port)


if __name__ == "__main__":
    main()
