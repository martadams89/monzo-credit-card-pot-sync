import hashlib
import logging
import os

from flask import Flask

from app.config import Config


def _static_version(app) -> str:
    try:
        with open(os.path.join(app.static_folder, "css", "dist", "output.css"), "rb") as css:
            return hashlib.sha256(css.read()).hexdigest()[:12]
    except OSError:
        return "dev"


def _trust_proxy_headers(app) -> None:
    """Behind a reverse proxy, POT_SYNC_TRUSTED_PROXIES=<number of proxies> makes the
    app use X-Forwarded-For/-Proto/-Host, so sign-in throttling applies per visitor
    rather than to the proxy's address, and https is detected. Off by default:
    trusting those headers without a proxy in front would let anyone spoof them."""
    try:
        proxies = int(os.environ.get("POT_SYNC_TRUSTED_PROXIES", "0"))
    except ValueError:
        proxies = 0
    if proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies, x_host=proxies)


def create_app(test_config=None):
    logging.basicConfig(level=logging.INFO)
    
    app = Flask(__name__, instance_relative_config=True)
    _trust_proxy_headers(app)
    if test_config is None:
        app.config.from_object(Config)
    else:
        app.config.from_mapping(test_config)

    from .core import sync_balance
    from .extensions import db, scheduler
    from .models.setting_repository import (
        SqlAlchemySettingRepository,  # Removed unused imports
    )

    db.init_app(app)
    with app.app_context():
        from .models.migrations import migrate_database

        migrate_database(db)

        from . import security

        if not app.config.get("SECRET_KEY"):
            app.config["SECRET_KEY"] = security.persistent_secret_key()

    from .web.accounts import accounts_bp
    from .web.auth import auth_bp
    from .web.health import health_bp
    from .web.home import home_bp
    from .web.login import login_bp
    from .web.logs import logs_bp
    from .web.pots import pots_bp
    from .web.security_settings import security_bp
    from .web.settings import settings_bp
    from .web.transactions import transactions_bp

    # Version static assets by content so browsers and proxies fetch the new
    # stylesheet after an upgrade instead of reusing a cached one that lacks the
    # classes new pages use.
    static_version = _static_version(app)

    @app.context_processor
    def inject_static_version():
        return {"static_version": static_version}

    app.register_blueprint(home_bp)
    app.register_blueprint(accounts_bp, url_prefix="/accounts")
    app.register_blueprint(pots_bp, url_prefix="/pots")
    app.register_blueprint(transactions_bp, url_prefix="/transactions")
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(settings_bp, url_prefix="/settings")
    app.register_blueprint(logs_bp, url_prefix="/logs")
    app.register_blueprint(security_bp, url_prefix="/settings/security")
    app.register_blueprint(login_bp)
    app.register_blueprint(health_bp)

    app.before_request(security.require_login)
    app.context_processor(security.inject_auth_context)

    # Skip scheduler setup when testing
    if app.config["TESTING"]:
        return app

    # Retrieve the configured interval for the sync loop
    with app.app_context():
        setting_repository = SqlAlchemySettingRepository(db)
        interval = setting_repository.get("sync_interval_seconds")

    scheduler.init_app(app)
    scheduler.add_job(
        id="sync_balance", func=sync_balance, trigger="interval", seconds=int(interval)
    )
    scheduler.start()

    return app
