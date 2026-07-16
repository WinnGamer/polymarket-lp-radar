import pytest

from phase2.reconcile import RestReconciler, _dedupe_rows


CONDITION = "0x" + "a" * 64
WALLET = "0x" + "1" * 40


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class HttpClient:
    def __init__(self, pages):
        self.pages = list(pages)
        self.offsets = []

    def get(self, _url, params, timeout):
        assert timeout == 15
        self.offsets.append(params["offset"])
        return Response(self.pages.pop(0))


def test_positions_are_paginated_and_scoped_to_deposit_wallet():
    first = [{"asset": str(index), "conditionId": CONDITION}
             for index in range(500)]
    second = [{"asset": "last", "conditionId": CONDITION}]
    http = HttpClient((first, second))
    reconciler = RestReconciler(object(), WALLET, (CONDITION,), http_client=http)
    rows = reconciler._fetch_positions()
    assert len(rows) == 501
    assert http.offsets == [0, 500]


def test_reconciliation_rows_are_deduplicated_by_stable_id():
    assert _dedupe_rows([{"id": "a"}, {"id": "a"}, {"id": "b"}], "id") == [
        {"id": "a"}, {"id": "b"}]


def test_conflicting_duplicate_rows_fail_closed():
    with pytest.raises(RuntimeError, match="conflicting"):
        _dedupe_rows([{"id": "a", "status": "LIVE"},
                      {"id": "a", "status": "MATCHED"}], "id")
