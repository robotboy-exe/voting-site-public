"""T256: the roster shape the operator described (ART or UB plus exactly 7 digits, any case) is accepted
by the app's own rules, through the real roster import route and the real voter login route.

Synthetic matric numbers only. If the app ever rejects one, this test fails and the app is not to be
changed to suit the helper: report it.
"""

import io

import psycopg

from tests.helpers import OWNER_URL, force_open_election
from tests.test_admin_routes import app, client, login_admin  # noqa: F401  (fixtures)

# (as typed in the roster file, canonical form the app stores)
SHAPES = [
    ("ART1234567", "ART1234567"),
    ("art2345678", "ART2345678"),
    ("Art3456789", "ART3456789"),
    ("aRt4567890", "ART4567890"),
    ("UB5678901", "UB5678901"),
    ("ub6789012", "UB6789012"),
    ("Ub7890123", "UB7890123"),
    ("uB8901234", "UB8901234"),
]


def _login(app, typed):
    voter = app.test_client()
    page = voter.get("/")
    cookie = [c for c in page.headers.getlist("Set-Cookie") if "login_csrf=" in c][0]
    value = cookie.split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{value}")
    return voter.post("/login", data={"csrf_token": csrf, "matric_number": typed})


def test_art_and_ub_seven_digit_matrics_pass_import_and_login(client, app):
    csv_text = "matric_number,name\n" + "".join(
        f"{typed},Synthetic Shape {i}\n" for i, (typed, _) in enumerate(SHAPES)
    )
    _, token_hash = login_admin(client, app, step_up=True)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post(
        "/admin/roster",
        data={"csrf_token": csrf, "action": "import",
              "roster_file": (io.BytesIO(csv_text.encode("utf-8")), "roster.csv")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 200
    assert f"Imported {len(SHAPES)} voters. The roster now has".encode() in res.data

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        stored = {r[0] for r in conn.execute(
            "SELECT matric_number FROM voter WHERE name LIKE 'Synthetic Shape %'").fetchall()}
        assert stored == {canon for _, canon in SHAPES}
        with conn.cursor() as cur:
            force_open_election(cur)

    for typed, canon in SHAPES:
        # the form as the roster had it, the canonical form, and a lower-case form with padding
        for attempt in (typed, canon, f"  {canon.lower()}\t"):
            resp = _login(app, attempt)
            assert resp.status_code == 303 and resp.headers["Location"] == "/ballot", (canon, attempt)
            assert "v_session=" in resp.headers.get("Set-Cookie", "")

    # control: the same shapes with the wrong digit count are simply not on the roster
    for wrong in ("ART123456", "UB12345678"):
        resp = _login(app, wrong)
        assert resp.status_code == 200 and b"not valid" in resp.data
