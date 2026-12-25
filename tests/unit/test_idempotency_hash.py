from payflow.services.idempotency import request_hash

PATH = "/v1/wallets/{wallet_id}/topup"


def _hash(body: dict[str, object], instance: str = "/v1/wallets/a/topup") -> str:
    return request_hash("POST", PATH, instance, body)


def test_key_order_does_not_matter() -> None:
    assert _hash({"a": 1, "b": {"c": 2, "d": 3}}) == _hash({"b": {"d": 3, "c": 2}, "a": 1})


def test_every_part_of_the_request_matters() -> None:
    base = _hash({"amount_minor": 100})
    assert len(base) == 64
    others = {
        _hash({"amount_minor": 101}),
        _hash({"amount_minor": "100"}),
        # The same amount for another wallet is another request.
        _hash({"amount_minor": 100}, instance="/v1/wallets/b/topup"),
        request_hash("PUT", PATH, "/v1/wallets/a/topup", {"amount_minor": 100}),
        request_hash("POST", "/v1/other", "/v1/wallets/a/topup", {"amount_minor": 100}),
    }
    assert base not in others
    assert len(others) == 5
