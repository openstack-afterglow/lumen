"""The chat image tool maps sizes/qualities a model invents onto what the image model offers."""

import pytest

from lumen.services.providers.errors import ProviderValidationError
from lumen.services.tool_runtime import image_tool

OFFERED = ["1024x1024:low", "1024x1024:high", "1536x1024:low", "1536x1024:high", "1024x1536:high"]


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    def validate(route, *, size, quality, n, edit, prompt):
        if f"{size}:{quality}" not in OFFERED:
            raise ProviderValidationError("unsupported")

    monkeypatch.setattr(image_tool.image_transport, "validate_image_request", validate)
    monkeypatch.setattr(image_tool.image_transport, "available_image_variants", lambda route: OFFERED)

    async def models(**_):
        return [{"model_id": 97}]

    async def resolve(model_id, **_):
        return {"model_id": model_id}

    monkeypatch.setattr(image_tool.routing, "list_api_models", models)
    monkeypatch.setattr(image_tool.routing, "resolve_model_by_id", resolve)
    monkeypatch.setattr(image_tool.get_settings(), "chat_default_image_model_id", None)


@pytest.mark.parametrize("arguments,expected", [
    ({"size": "1024x1024", "quality": "low"}, ("1024x1024", "low")),  # valid request is kept
    ({"size": "256x256", "quality": "high"}, ("1024x1024", "high")),  # invented square size
    ({"size": "512x768", "quality": "high"}, ("1024x1536", "high")),  # portrait stays portrait
    ({"size": "1792x1024"}, ("1536x1024", "high")),  # landscape, any quality
    ({"quality": "ultra"}, ("1024x1024", "high")),  # unknown quality
])
async def test_requests_map_to_the_closest_offered_variant(arguments, expected):
    request = await image_tool._model_request({"prompt": "a blue ball", **arguments})
    assert (request["size"], request["quality"]) == expected and request["model_row_id"] == 97
