"""The request-origin dependency: an ``X-API-Key`` header means ``API``.

``get_request_origin`` reports how a request authenticated without re-running
authentication. The authoritative source is the method ``get_current_user``
recorded on the request; an ``X-API-Key`` header is the pre-gateway fallback (an
API key wins over the bearer token, because that is the credential the API
actually uses). It must never reject a request on its own.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.domain.conversions.value_object.job_origin import JobOrigin
from src.presentation.api.dependencies.auth_dependencies import (
    _STATE_AUTH_METHOD,
    RequestOrigin,
    get_request_origin,
)


def _request(*, api_key: str | None = None, method: str | None = None) -> Request:
    headers = [] if api_key is None else [(b"x-api-key", api_key.encode())]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/credits/balance",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("1.2.3.4", 1234),
            "root_path": "",
        }
    )
    if method is not None:
        setattr(request.state, _STATE_AUTH_METHOD, method)
    return request


def test_api_key_header_reports_api() -> None:
    assert get_request_origin(_request(api_key="tr_abc123")) is JobOrigin.API


def test_absent_api_key_header_reports_web() -> None:
    assert get_request_origin(_request()) is JobOrigin.WEB


def test_blank_api_key_header_reports_web() -> None:
    """An empty header is not a credential, and ``get_current_user`` ignores it too."""
    assert get_request_origin(_request(api_key="")) is JobOrigin.WEB


def test_the_authenticated_method_wins_over_a_stray_header() -> None:
    """A request authenticated by a bearer token is ``WEB`` even if it also
    carries an ``X-API-Key``; the recorded method is what actually authenticated."""
    assert (
        get_request_origin(_request(api_key="tr_abc123", method="bearer"))
        is JobOrigin.WEB
    )


def _origin_client() -> TestClient:
    """A throwaway app whose only dependency is the ``RequestOrigin`` alias.

    This exercises the alias through FastAPI's dependency resolution, which the
    direct calls above cannot — a broken ``Depends`` wiring would only show up
    here.
    """
    app = FastAPI()

    @app.get("/origin")
    async def _origin(origin: RequestOrigin) -> dict[str, str]:
        return {"origin": origin.value}

    return TestClient(app)


def test_alias_resolves_to_api_when_the_header_is_present() -> None:
    response = _origin_client().get("/origin", headers={"X-API-Key": "tr_live"})

    assert response.status_code == 200
    assert response.json() == {"origin": "API"}


def test_alias_resolves_to_web_when_the_header_is_absent() -> None:
    response = _origin_client().get("/origin")

    assert response.status_code == 200
    assert response.json() == {"origin": "WEB"}
