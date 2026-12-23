import httpx
import pytest

from app.publishers.base import TerminalPublishError, TransientPublishError
from app.publishers.graph_api import GraphApiPublisher


@pytest.mark.asyncio
async def test_mock_publisher_full_flow():
    publisher = GraphApiPublisher(mock_publish=True)
    container = await publisher.create_container(
        ig_user_id="12345",
        access_token=None,
        image_url="https://example.com/a.jpg",
        caption="hi",
    )
    assert container.container_id.startswith("mock_container_")
    status = await publisher.check_container_status(container_id=container.container_id, access_token=None)
    assert status.status_code == "FINISHED"
    published = await publisher.publish_container(
        ig_user_id="12345",
        access_token=None,
        creation_id=container.container_id,
    )
    assert published.media_id.startswith("mock_media_")


@pytest.mark.asyncio
async def test_live_publisher_calls_v27_endpoints():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "c_1"})
        if request.url.path.endswith("/c_1"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.url.path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m_1"})
        return httpx.Response(404, json={"error": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        publisher = GraphApiPublisher(mock_publish=False, api_version="v27.0", http_client=client)
        container = await publisher.create_container(
            ig_user_id="1784",
            access_token="tok",
            image_url="https://example.com/img.jpg",
            caption="cap",
        )
        status = await publisher.check_container_status(container_id=container.container_id, access_token="tok")
        published = await publisher.publish_container(
            ig_user_id="1784",
            access_token="tok",
            creation_id=container.container_id,
        )
    assert container.container_id == "c_1"
    assert status.status_code == "FINISHED"
    assert published.media_id == "m_1"
    assert calls[0] == ("POST", "https://graph.instagram.com/v27.0/1784/media")
    assert calls[1][0] == "GET" and "/v27.0/c_1?fields=status_code" in calls[1][1]
    assert calls[2] == ("POST", "https://graph.instagram.com/v27.0/1784/media_publish")


@pytest.mark.asyncio
async def test_live_publisher_error_classification():
    def handler_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "temporary"}})

    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "invalid token"}})

    def handler_expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": "EXPIRED"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_503)) as c503:
        pub = GraphApiPublisher(mock_publish=False, http_client=c503)
        with pytest.raises(TransientPublishError):
            await pub.create_container(ig_user_id="1", access_token="t", image_url="https://example.com/1.jpg", caption="c")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_400)) as c400:
        pub = GraphApiPublisher(mock_publish=False, http_client=c400)
        with pytest.raises(TerminalPublishError):
            await pub.create_container(ig_user_id="1", access_token="t", image_url="https://example.com/1.jpg", caption="c")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_expired)) as cexp:
        pub = GraphApiPublisher(mock_publish=False, http_client=cexp)
        with pytest.raises(TerminalPublishError):
            await pub.check_container_status(container_id="c_1", access_token="t")
