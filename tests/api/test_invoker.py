from fastapi.testclient import TestClient

from framex.consts import API_STR


def test_proxy_dependency_returns_unwrapped_data(client: TestClient) -> None:
    response = client.get(f"{API_STR}/evoke_proxy")
    assert response.json()["data"] == {"value": 42}


def test_evoke_echo(client: TestClient) -> None:
    params = {"message": "hello world"}
    res = client.get(f"{API_STR}/evoke_echo", params=params).json()
    assert res["status"] == 200
    assert res["data"] == [
        params["message"],
        f"This message is being streamed., {params['message']}",
        "hello world,{'id': 1, 'name': 'test name'}",
        "remote_sleepremote_func_with_params: 123remote_func_asyncremote_func_async_with_params: 100,abc",
        {"age": 18, "uid": 1, "uname": "alias"},
    ]
