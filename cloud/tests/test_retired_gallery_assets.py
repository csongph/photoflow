from fastapi.testclient import TestClient

from cloud.app.main import app


def test_retired_card_and_photo_strip_assets_return_404():
    client = TestClient(app)

    assert client.get("/api/gallery/retired/card-template.png").status_code == 404
    assert client.get("/api/gallery/retired/photo-strip/festival/3.png").status_code == 404
