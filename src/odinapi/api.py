"""Legacy PostgreSQL application factory."""

from .http_app import create_http_app, load_swagger_specs as load_swagger_specs
from .odin_config import Config, ProdConfig, TestConfig
from .pg_database import db


def create_app(config: Config = ProdConfig()):
    app = create_http_app(config)
    db.init_app(app)
    return app


def run():
    return create_app(TestConfig())
