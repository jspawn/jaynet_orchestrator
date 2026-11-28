"""Middleware authentication/CSRF policy regressions."""
import httpx
import pytest


@pytest.mark.asyncio
async def test_cross_origin_cookie_mutation_returns_json_403(web_app, web_client):
    app = web_app()
    async with web_client(app) as client:
        response = await client.post(
            "/api/account/password", json={},
            headers={"sec-fetch-site": "cross-site"})
    assert response.status_code == 403
    assert response.json() == {"detail": "cross-origin mutation refused"}


@pytest.mark.asyncio
async def test_bearer_can_read_2fa_status_but_not_cookie_only_mutations(web_app):
    app = web_app(env={"JAYNET_WEB_TOKEN": "test-token"})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        headers = {"Authorization": "Bearer test-token"}
        status = await client.get("/api/2fa/status", headers=headers)
        assert status.status_code == 200
        denied = await client.post("/api/account/logout-all", headers=headers)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "cookie session required"}


@pytest.mark.asyncio
async def test_origin_host_comparison_is_case_insensitive(web_app, web_client):
    app = web_app()
    async with web_client(app) as client:
        response = await client.post(
            "/api/account/password", json={},
            headers={"host": "T", "origin": "http://t",
                     "sec-fetch-site": "same-origin"})
    # The policy passes; the route's own validation may still reject the body.
    assert response.status_code != 403
