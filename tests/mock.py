from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import UploadFile

from framex.utils import cache_decode, cache_encode
from tests.consts import MOCK_RESPONSE

upstream = FastAPI(openapi_url=None)


@upstream.get("/api/v1/openapi.json")
async def upstream_docs(request: Request):
    if request.headers.get("Authorization") != "i_am_proxy_docs_auth_keys":
        raise HTTPException(401)
    return MOCK_RESPONSE


@upstream.get("/api/v1/proxy/mock/info")
async def upstream_info():
    return {"info": "i_am_mock_proxy_info"}


@upstream.get("/api/v1/proxy/mock/value")
async def upstream_value():
    return {"status": 200, "data": {"value": 42}}


@upstream.get("/proxy/mock/get")
@upstream.post("/proxy/mock/post")
@upstream.get("/proxy/mock/auth/get")
@upstream.get("/proxy/mock/auth/sget")
async def upstream_echo(request: Request):
    key = {
        "/proxy/mock/auth/get": "i_am_proxy_general_auth_keys",
        "/proxy/mock/auth/sget": "i_am_proxy_special_auth_keys",
    }.get(request.url.path)
    if key and request.headers.get("Authorization") != key:
        raise HTTPException(401)
    return {"method": request.method, "params": dict(request.query_params)}


@upstream.post("/proxy/mock/post_model")
async def upstream_model(request: Request):
    return {"method": request.method, "body": await request.json()}


@upstream.post("/proxy/mock/upload")
async def upstream_upload(request: Request):
    async with request.form() as form:
        return {
            "method": request.method,
            "params": dict(request.query_params),
            "body": {k: item for k, item in form.items() if isinstance(item, str)},
            "files": [
                {"field": k, "filename": item.filename, "content_type": item.content_type}
                for k, item in form.multi_items()
                if isinstance(item, UploadFile)
            ],
        }


@upstream.post("/api/v1/proxy/remote")
async def upstream_function(request: Request):
    if request.headers.get("Authorization") != "i_am_proxy_func_auth_keys":
        raise HTTPException(401)
    body = await request.json()
    result = {"result": cache_decode(body["func_name"]), "data": cache_decode(body["data"])}
    return {"status": 200, "data": cache_encode(result)}


def mock_repository_fetch_json(url: str, headers: dict[str, str] | None = None):
    headers = headers or {}
    if url.endswith("/releases/latest") and "api.github.com/repos/" in url:
        return {"tag_name": "v9.9.9"}
    if url.endswith("/releases/permalink/latest") and "/api/v4/projects/" in url:
        if headers.get("PRIVATE-TOKEN") == "gitlab-private-token":
            return {"tag_name": "v8.8.8"}
        return None
    raise AssertionError(f"Unexpected repository metadata request: {url}")
