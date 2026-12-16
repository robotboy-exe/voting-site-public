"""T338: a refused admin submission shows its plain message.

require_admin passed error_message= to base.html, which only prints page_error, so the 400 page was blank.
"""
from tests.test_candidate_images import _admin_token, web  # noqa: F401
from tests.test_t296_page_token import last_seen, old_token

MESSAGE = "This page is out of date. Reload it and try again."


def test_expired_token_on_a_lifecycle_action_shows_the_message_and_writes_nothing(web):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)

    res = client.post("/admin/election/open",
                      data={"csrf_token": old_token(app, th, ctx=f"admin_election_{th.hex()}")})

    page = res.get_data(as_text=True)
    assert res.status_code == 400
    assert f'<div class="alert alert-error" role="alert">{MESSAGE}</div>' in page
    assert last_seen(th) == before


def test_forged_and_missing_tokens_show_the_same_message(web):
    app, client, static = web
    th = _admin_token(app, client)
    for data in ({}, {"csrf_token": "not-a-token"}):
        res = client.post("/admin/election/close", data=data)
        assert res.status_code == 400
        assert MESSAGE in res.get_data(as_text=True)
