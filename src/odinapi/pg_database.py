import re

from flask import current_app, has_app_context
from werkzeug.local import LocalProxy
from flask_sqlalchemy import SQLAlchemy

_postgres = SQLAlchemy()


def _database():
    if has_app_context() and "odin_archive_database" in current_app.extensions:
        return current_app.extensions["odin_archive_database"]
    return _postgres


# Legacy handlers share this interface. The archive app installs its own
# request-scoped reader and never initializes a PostgreSQL engine.
db = LocalProxy(_database)

pattern = re.compile(r"\s+")


def squeeze_query(query: str) -> str:
    log_friendly_query = re.sub(pattern, " ", query)
    return log_friendly_query.strip()
