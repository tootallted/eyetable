from typing import Any

from eyetable.connectors.base import Connector
from eyetable.connectors.curl_source import CurlConnector
from eyetable.connectors.database import DatabaseConnector
from eyetable.connectors.dbtable import DbTableConnector
from eyetable.connectors.file import FileConnector
from eyetable.connectors.postman import PostmanConnector
from eyetable.network import Network

CONNECTORS: dict[str, type[Connector]] = {
    CurlConnector.type: CurlConnector,
    DatabaseConnector.type: DatabaseConnector,
    DbTableConnector.type: DbTableConnector,
    FileConnector.type: FileConnector,
    PostmanConnector.type: PostmanConnector,
}


def build_connector(type_: str, config: dict[str, Any], network: Network | None = None) -> Connector:
    try:
        cls = CONNECTORS[type_]
    except KeyError:
        raise ValueError(f"unknown source type {type_!r}; known: {', '.join(sorted(CONNECTORS))}") from None
    if network is not None and network.guard is not None and type_ not in ("curl", "dbtable", "file"):
        raise ValueError(f"{type_} sources aren't available here")  # what a tenant's guard doesn't cover
    if type_ == "dbtable" and "dynamics" in config:
        from eyetable.dynamics import DynamicsConnector

        return DynamicsConnector(config, network=network)
    if cls in (CurlConnector, PostmanConnector, DbTableConnector):  # they open connections of their own
        return cls(config, network=network)
    return cls(config)


__all__ = ["CONNECTORS", "Connector", "CurlConnector", "DatabaseConnector", "FileConnector", "PostmanConnector", "build_connector"]
