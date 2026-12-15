import importlib
from collections.abc import Callable
from functools import partial, wraps
from typing import Any, Literal, Optional, Union, get_args, get_origin

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field

from framex.plugin.load import register_proxy_func
from framex.plugin.on import on_proxy


class MatchMataConfig(BaseModel):
    disable_duplicate_school_detect: bool = Field(False, alias="disableDuplicateSchoolDetect")
    enable_talent_find: bool = Field(False, alias="enableTalentFind")
    use_fast: bool = Field(True, alias="useFast")
    max_team_member: int = Field(2, alias="maxTeamMember")
    cache: dict[str, str] = Field({})
    disable_cache: bool = Field(True, alias="disableCache")
    enable_random_sort_team: bool = Field(False, alias="enableRandomSortTeam")
    user_star_display: bool = Field(True, alias="userStarDisplay")
    ignore_teacher_score: bool = Field(False, alias="ignoreTeacherScore")
    algorithm_version: Literal["v3", "anchor"] = Field("anchor", alias="algorithmVersion")
    advanced_match: bool = Field(False, alias="advancedMatch")
    is_search_all: bool = Field(False, alias="isSearchAll")
    enable_matching_for_enterprise: bool = Field(False, alias="enableMatchingForEnterprise")

    model_config = ConfigDict(populate_by_name=True)


def resolve_base_type(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin is Union:
        args = get_args(annotation)
        for arg in args:
            if arg is not type(None):
                return resolve_base_type(arg)
    if origin is Literal:
        return str
    return origin or annotation


def get_alias_set(fields: dict[str, Any]) -> set[str]:
    return {field.alias or name for name, field in fields.items()}


def get_alias_type_map(fields: dict[str, Any]) -> dict[str, type]:
    return {(field.alias or name): resolve_base_type(field.annotation) for name, field in fields.items()}


def test_resolve_annotation():
    builder = importlib.import_module("framex.plugins.proxy.builder")
    resolve_annotation: Callable = getattr(builder, "resolve_annotation")
    create_pydantic_model: Callable = getattr(builder, "create_pydantic_model")
    reset_created_models: Callable = getattr(builder, "reset_created_models")
    reset_created_models()

    # Test BaseType gen
    assert resolve_annotation({"type": "string", "title": "Task"}, {}) is str
    assert (
        resolve_annotation({"items": {"type": "string"}, "type": "array", "title": "Sub Tasks", "default": []}, {})
        == list[str]
    )
    assert (
        resolve_annotation({"items": {"type": "number"}, "type": "array", "title": "Weights", "default": []}, {})
        == list[float]
    )

    # Test BaseModel gen
    prop_schema: dict[str, Any] = {"$ref": "#/components/schemas/MatchMataConfig"}
    components = {
        "MatchMataConfig": {
            "properties": {
                "disableDuplicateSchoolDetect": {
                    "type": "boolean",
                    "title": "Disableduplicateschooldetect",
                    "default": False,
                },
                "enableTalentFind": {"type": "boolean", "title": "Enabletalentfind", "default": False},
                "useFast": {"type": "boolean", "title": "Usefast", "default": True},
                "maxTeamMember": {"type": "integer", "title": "Maxteammember", "default": 2},
                "cache": {
                    "additionalProperties": {"type": "string"},
                    "type": "object",
                    "title": "Cache",
                    "default": {},
                },
                "disableCache": {"type": "boolean", "title": "Disablecache", "default": True},
                "enableRandomSortTeam": {"type": "boolean", "title": "Enablerandomsortteam", "default": False},
                "userStarDisplay": {"type": "boolean", "title": "Userstardisplay", "default": True},
                "ignoreTeacherScore": {"type": "boolean", "title": "Ignoreteacherscore", "default": False},
                "algorithmVersion": {
                    "type": "string",
                    "enum": ["v3", "anchor"],
                    "title": "Algorithmversion",
                    "default": "anchor",
                },
                "advancedMatch": {"type": "boolean", "title": "Advancedmatch", "default": False},
                "isSearchAll": {"type": "boolean", "title": "Issearchall", "default": False},
                "enableMatchingForEnterprise": {
                    "type": "boolean",
                    "title": "Enablematchingforenterprise",
                    "default": False,
                },
            },
            "type": "object",
            "title": "MatchMataConfig",
        }
    }
    f1 = resolve_annotation(prop_schema, components).model_fields
    f2 = MatchMataConfig.model_fields

    assert get_alias_type_map(f1) == get_alias_type_map(f2), "Alias sets do not match"

    assert (
        resolve_annotation(
            {"anyOf": [{"items": {"type": "string"}, "type": "array"}, {"type": "string"}], "title": "Values"}, {}
        )
        == list[str] | str
    )
    assert (
        str(
            resolve_annotation(
                {"type": "array", "items": {"$ref": "#/components/schemas/MatchMataConfig"}, "title": "Values"},
                components,
            )
        )
        == "list[framex.plugins.proxy.builder.MatchMataConfig]"
    )

    # Test Exception
    with pytest.raises(RuntimeError) as exc_info:
        resolve_annotation({"$ref": "#/components/schemas/MatchMataConfig"}, {})

    assert "Unsupported prop_schema" in str(exc_info.value)

    # Test BaseModel gen
    model_schema = {
        "properties": {
            "dimensions": {"$ref": "#/components/schemas/Dimensions"},
            "global_filters": {"anyOf": [{"$ref": "#/components/schemas/GlobalFilters"}, {"type": "null"}]},
            "top_k": {"anyOf": [{"type": "integer"}, {"type": "null"}], "title": "Top K"},
        },
        "type": "object",
        "required": ["dimensions"],
        "title": "FetchCompanyByDimInfoRequest",
    }
    components = {
        "DimensionItem": {
            "properties": {
                "query_vector_text": {"type": "string", "title": "Query Vector Text"},
                "weight": {"type": "number", "title": "Weight"},
            },
            "type": "object",
            "required": ["query_vector_text", "weight"],
            "title": "DimensionItem",
        },
        "Dimensions": {
            "properties": {
                "dim_products": {"anyOf": [{"$ref": "#/components/schemas/DimensionItem"}, {"type": "null"}]},
                "dim_partners": {"anyOf": [{"$ref": "#/components/schemas/DimensionItem"}, {"type": "null"}]},
            },
            "type": "object",
            "title": "Dimensions",
        },
        "FetchCompanyByDimInfoRequest": {
            "properties": {
                "dimensions": {"$ref": "#/components/schemas/Dimensions"},
                "global_filters": {"anyOf": [{"$ref": "#/components/schemas/GlobalFilters"}, {"type": "null"}]},
                "top_k": {"anyOf": [{"type": "integer"}, {"type": "null"}], "title": "Top K"},
            },
            "type": "object",
            "required": ["dimensions"],
            "title": "FetchCompanyByDimInfoRequest",
        },
        "GlobalFilters": {
            "properties": {
                "provinces": {
                    "anyOf": [{"items": {"type": "string"}, "type": "array"}, {"type": "string"}, {"type": "null"}],
                    "title": "Provinces",
                },
                "cities": {
                    "anyOf": [{"items": {"type": "string"}, "type": "array"}, {"type": "string"}, {"type": "null"}],
                    "title": "Cities",
                },
                "is_listed": {"anyOf": [{"type": "integer"}, {"type": "null"}], "title": "Is Listed"},
            },
            "type": "object",
            "title": "GlobalFilters",
        },
        "HTTPValidationError": {
            "properties": {
                "detail": {
                    "items": {"$ref": "#/components/schemas/ValidationError"},
                    "type": "array",
                    "title": "Detail",
                }
            },
            "type": "object",
            "title": "HTTPValidationError",
        },
        "ValidationError": {
            "properties": {
                "loc": {
                    "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                    "type": "array",
                    "title": "Location",
                },
                "msg": {"type": "string", "title": "Message"},
                "type": {"type": "string", "title": "Error Type"},
            },
            "type": "object",
            "required": ["loc", "msg", "type"],
            "title": "ValidationError",
        },
    }
    model = create_pydantic_model("FetchCompanyByDimInfoRequest", model_schema, components)
    fields = model.model_fields
    assert set(fields.keys()) == {"dimensions", "global_filters", "top_k"}
    assert fields["dimensions"].is_required() is True
    assert fields["global_filters"].default is None
    assert fields["top_k"].default is None
    # Check annotation types
    assert fields["top_k"].annotation == int | None


def test_resolve_default():
    builder = importlib.import_module("framex.plugins.proxy.builder")
    resolve_default: Callable = getattr(builder, "resolve_default")

    assert resolve_default(int) == 0
    assert resolve_default(str) == ""
    assert resolve_default(list[int]) == []
    assert resolve_default(dict[str, int]) == {}
    assert resolve_default(set[int]) == set()
    assert resolve_default(Union[int, str]) == 0  # noqa
    assert resolve_default(Optional[int]) is None  # noqa
    assert resolve_default(MatchMataConfig) == MatchMataConfig()

    with pytest.raises(RuntimeError) as exc_info:
        resolve_default(lambda x: x)
    assert "Cannot instantiate default" in str(exc_info.value)


class SubModel(BaseModel):
    id: int
    name: str


class ExchangeModel(BaseModel):
    id: str
    name: int
    model: SubModel


def supply_exception(func):
    @wraps(func)
    async def wrapper(*_: Any, **__: Any) -> None:
        raise RuntimeError("I am def supply_exception(func): exception")

    return wrapper


@on_proxy()
async def local_exchange_key_value(a_str: str, b_int: int, c_model: ExchangeModel) -> Any:
    return {"a_str": a_str, "b_int": b_int, "c_model": c_model}


@on_proxy()
@supply_exception
async def remote_exchange_key_value(a_str: str, b_int: int, c_model: ExchangeModel) -> Any:
    raise RuntimeError("This function should be called remotely")


@pytest.mark.order(1)
async def test_on_proxy_local_call():
    await register_proxy_func(local_exchange_key_value)
    res = await local_exchange_key_value(
        a_str="test", b_int=123, c_model=ExchangeModel(id="id_1", name=100, model=SubModel(id=1, name="sub_name"))
    )
    assert res["a_str"] == "test"
    assert res["b_int"] == 123
    model = res["c_model"]
    assert model.id == "id_1"
    assert model.name == 100
    assert model.model.id == 1
    assert model.model.name == "sub_name"


@pytest.mark.usefixtures("client")
async def test_on_proxy_remote_call():
    res = await remote_exchange_key_value(
        a_str="test", b_int=123, c_model=ExchangeModel(id="id_1", name=100, model=SubModel(id=1, name="sub_name"))
    )
    assert res["result"] == "tests.test_plugins.remote_exchange_key_value"
    assert res["data"] == {
        "a_str": "test",
        "b_int": 123,
        "c_model": ExchangeModel(id="id_1", name=100, model=SubModel(id=1, name="sub_name")),
    }


async def test_proxy_reuses_client_without_sharing_cookies_or_leaking_streams(monkeypatch):
    proxy_module = importlib.import_module("framex.plugins.proxy")
    closed = []

    class FailingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"first"
            raise RuntimeError("upstream failed")

        async def aclose(self):
            closed.append(True)

    def respond(request):
        assert "cookie" not in request.headers
        if request.url.path == "/stream":
            return httpx.Response(200, stream=FailingStream())
        return httpx.Response(200, headers={"Set-Cookie": "user=first"}, json={"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))
    plugin = proxy_module.ProxyPlugin()
    async with plugin.client:
        assert await plugin.fetch_response(method="GET", url="https://example.test/") == {"ok": True}
        stream = await plugin.fetch_response(stream=True, method="GET", url="https://example.test/stream")
        with pytest.raises(RuntimeError, match="upstream failed"):
            [chunk async for chunk in stream]
        assert closed == [True]
        stream = await plugin.fetch_response(stream=True, method="GET", url="https://example.test/stream")
        assert await anext(stream) == "first"
        await stream.aclose()
        assert closed == [True, True]
        assert await plugin.fetch_response(method="GET", url="https://example.test/") == {"ok": True}
    assert plugin.client.is_closed
