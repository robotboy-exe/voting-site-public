"""T287: screens without numbers. Switches instead of screen numbers; screens are runs of adjacent positions.

Three layers: the pure browser model (run under node, skipped without node), the server's rebuild of
the group field from the posted switches, and the saved-ballot notice for non-adjacent groups.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest

from app import ballot_form, ballot_screens
from tests.test_candidate_images import OWNER_URL, _admin_token, web  # noqa: F401
from tests.test_t276_ballot_editor import _csrf, editor_fields, stored

MODEL = Path(__file__).resolve().parent.parent / "app" / "static" / "ballot-screens-model.js"
NODE = shutil.which("node")


def run_model(script):
    """Run `script` with `M` bound to the model, return its JSON output."""
    if NODE is None:
        pytest.skip("node is not available (NOT VERIFIED)")
    code = (f"const M=require({json.dumps(str(MODEL))});"
            "const mk=(s)=>s.split('').map((c,i)=>({id:i,join:c==='1'}));"
            "const show=(cs)=>cs.map(c=>c.id+(c.join?'+':'')).join(' ');"
            f"{script}")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def adjacent(shown):
    """True when every screen in a 'a b+ c' string is a contiguous run starting at a non-joined card."""
    return not shown.startswith(" ") and shown.split()[0][-1] != "+"


# --- the model never breaks the screen invariants --------------------------------------------------

def test_model_first_card_never_joins_and_screens_are_runs():
    out = run_model("let c=mk('1011');M.setJoin(c,c[0],true);console.log(JSON.stringify([c[0].join,M.screenNumbers(c)]))")
    assert json.loads(out) == [False, [1, 2, 2, 2]]


# Cards below are written as join flags: '01011' is screens [0 1] and [2 3 4]. `show` prints
# card ids, with "+" after a card that is joined to the one above it.

def test_model_moving_a_screen_moves_all_its_members_together():
    assert run_model("let c=mk('01011');c=M.moveScreen(c,c[1],1);console.log(show(c))") == "2 3+ 4+ 0 1+"
    assert run_model("let c=mk('01011');c=M.moveScreen(c,c[3],-1);console.log(show(c))") == "2 3+ 4+ 0 1+"
    assert run_model("let c=mk('01011');c=M.moveScreen(c,c[0],-1);console.log(show(c))") == "0 1+ 2 3+ 4+"
    assert run_model("let c=mk('01011');c=M.moveScreen(c,c[4],1);console.log(show(c))") == "0 1+ 2 3+ 4+"


def test_model_a_single_position_moves_to_the_previous_or_next_screen():
    # to the previous screen: joins its end
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[2],-1);console.log(show(c))") == "0 1+ 2+ 3 4+"
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[3],-1);console.log(show(c))") == "0 1+ 3+ 2 4+"
    # to the next screen: joins its start
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[1],1);console.log(show(c))") == "0 1 2+ 3+ 4+"
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[0],1);console.log(show(c))") == "1 0 2+ 3+ 4+"
    # no previous screen, no next screen: nothing moves
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[0],-1);console.log(show(c))") == "0 1+ 2 3+ 4+"
    assert run_model("let c=mk('01011');c=M.moveToScreen(c,c[4],1);console.log(show(c))") == "0 1+ 2 3+ 4+"
    # a screen of one that moves away disappears (it merged into the neighbour)
    assert run_model("let c=mk('0000');c=M.moveToScreen(c,c[2],-1);console.log(show(c))") == "0 1 2+ 3"


def test_model_within_screen_moves_never_cross_a_boundary():
    assert run_model("let c=mk('01011');c=M.moveWithin(c,c[0],1);console.log(show(c))") == "1 0+ 2 3+ 4+"
    assert run_model("let c=mk('01011');c=M.moveWithin(c,c[3],-1);console.log(show(c))") == "0 1+ 3 2+ 4+"
    assert run_model("let c=mk('01011');c=M.moveWithin(c,c[1],1);console.log(show(c))") == "0 1+ 2 3+ 4+"
    assert run_model("let c=mk('01011');c=M.moveWithin(c,c[2],-1);console.log(show(c))") == "0 1+ 2 3+ 4+"
    assert run_model("let c=mk('000');c=M.moveWithin(c,c[1],1);console.log(show(c))") == "0 1 2"


# T292: the Screens card. One pair of arrows per row; a joined box is jumped over whole, a member
# moves inside its box and leaves only past an edge; the link toggle joins or splits neighbours.

def test_model_step_jumps_over_a_whole_joined_box():
    # '0100' = screens [0 1] [2] [3]; '0010' = [0] [1 2] [3]
    assert run_model("let c=mk('0100');c=M.step(c,c[2],-1);console.log(show(c))") == "2 0 1+ 3"      # over the whole box
    assert run_model("let c=mk('0100');c=M.step(c,c[3],-1);console.log(show(c))") == "0 1+ 3 2"      # over a single screen
    assert run_model("let c=mk('0010');c=M.step(c,c[0],1);console.log(show(c))") == "1 2+ 0 3"       # down over the box [1 2]
    assert run_model("let c=mk('0010');c=M.step(c,c[3],-1);console.log(show(c))") == "0 3 1 2+"      # up over the box [1 2]
    assert run_model("let c=mk('000');c=M.step(c,c[0],-1);console.log(show(c))") == "0 1 2"          # nothing above
    assert run_model("let c=mk('000');c=M.step(c,c[2],1);console.log(show(c))") == "0 1 2"           # nothing below
    assert run_model("let c=mk('0100');c=M.step(c,c[3],1);console.log(show(c))") == "0 1+ 2 3"


def test_model_step_inside_a_box_stays_inside_and_leaves_only_past_an_edge():
    # '00110' = [0] [1 2 3] [4]
    assert run_model("let c=mk('00110');c=M.step(c,c[2],1);console.log(show(c))") == "0 1 3+ 2+ 4"    # inside: swaps with 3
    assert run_model("let c=mk('00110');c=M.step(c,c[2],-1);console.log(show(c))") == "0 2 1+ 3+ 4"   # inside: swaps with 1
    assert run_model("let c=mk('0100');c=M.step(c,c[0],1);console.log(show(c))") == "1 0+ 2 3"        # box [0 1], stays a box
    # past the top edge: its own screen just above the box; the rest stay joined
    assert run_model("let c=mk('00110');c=M.step(c,c[1],-1);console.log(show(c))") == "0 1 2 3+ 4"
    # past the bottom edge: its own screen just below the box
    assert run_model("let c=mk('00110');c=M.step(c,c[3],1);console.log(show(c))") == "0 1 2+ 3 4"
    # a two-card box that loses a member leaves two single screens
    assert run_model("let c=mk('0010');c=M.step(c,c[2],1);console.log(show(c))") == "0 1 2 3"


def test_model_toggle_join_only_links_neighbours_and_split_cuts_a_box_in_two():
    assert run_model("let c=mk('000');c=M.toggleJoin(c,c[1]);console.log(show(c))") == "0 1+ 2"
    assert run_model("let c=mk('000');c=M.toggleJoin(c,c[0]);console.log(show(c))") == "0 1 2"        # first never joins
    assert run_model("let c=mk('0111');c=M.toggleJoin(c,c[2]);console.log(show(c))") == "0 1+ 2 3+"   # split in the middle
    assert run_model("let c=mk('0111');c=M.toggleJoin(c,c[1]);console.log(show(c))") == "0 1 2+ 3+"


def test_model_removing_a_position_inside_a_box_keeps_the_rest_joined():
    # '00110' = [0] [1 2 3] [4]
    assert run_model("let c=mk('00110');c=M.removeCard(c,c[2]);console.log(show(c))") == "0 1 3+ 4"    # middle member
    assert run_model("let c=mk('00110');c=M.removeCard(c,c[1]);console.log(show(c))") == "0 2 3+ 4"    # head: next heads it, never joins above
    assert run_model("let c=mk('0010');c=M.removeCard(c,c[2]);console.log(show(c))") == "0 1 3"        # box shrinks to a single screen


def test_model_remove_head_of_a_screen_promotes_the_next_member():
    assert run_model("let c=mk('01011');c=M.removeCard(c,c[2]);console.log(show(c))") == "0 1+ 3 4+"
    assert run_model("let c=mk('01011');c=M.removeCard(c,c[0]);console.log(show(c))") == "1 2 3+ 4+"
    assert run_model("let c=mk('01011');c=M.removeCard(c,c[3]);console.log(show(c))") == "0 1+ 2 4+"


def test_model_a_new_position_is_a_screen_of_its_own():
    assert run_model("let c=mk('01');c=M.appendCard(c,{id:9,join:true});console.log(show(c))") == "0 1+ 9"


def test_model_random_operations_never_put_a_stranger_inside_a_screen():
    script = """
      let seed = 12345; const rnd = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
      let bad = 0, steps = 0;
      const screensOf = (c) => M.runsOf(c).map(r => r.map(i => c[i].id));
      for (let round = 0; round < 400; round++) {
        let c = mk('0' + Array.from({length: 1 + rnd(7)}, () => rnd(2)).join(''));
        let nextId = c.length;
        for (let k = 0; k < 40; k++) {
          const card = c[rnd(c.length)], op = rnd(10), before = screensOf(c), pre = show(c);
          let touched = (op === 2 || op === 3 || op === 5) ? card.id : -1;
          if (op === 0) c = M.moveScreen(c, card, -1);
          else if (op === 1) c = M.moveScreen(c, card, 1);
          else if (op === 2) c = M.moveToScreen(c, card, -1);
          else if (op === 3) c = M.moveToScreen(c, card, 1);
          else if (op === 4) c = M.moveWithin(c, card, rnd(2) ? 1 : -1);
          else if (op === 5 && c.length > 1) c = M.removeCard(c, card);
          else if (op === 7 || op === 8) c = M.step(c, card, op === 7 ? -1 : 1);
          else if (op === 9) c = M.toggleJoin(c, card);
          else c = M.appendCard(c, {id: nextId++, join: false});
          steps++;
          if (c[0].join) bad++;
          if (op === 7 || op === 8) {                 // a stepped card is never inside a stranger's screen
            const mine = screensOf(c).find(a => a.includes(card.id));
            const was = before.find(a => a.includes(card.id));
            touched = mine.length > 1 ? -1 : card.id;   // still in a joined screen: it moved inside it
            if (mine.length > 1 && (mine.length !== was.length || mine.some(id => !was.includes(id)))) bad++;
          }
          if (op === 9) continue;                     // a toggle changes boundaries, not order: checked by the tests above
          if (show(c) === pre) continue;           // nothing moved: nothing to check
          const ids = c.map(x => x.id), after = screensOf(c);
          // every screen that existed before, minus the card that was moved or removed, is still
          // one unbroken run, and it is still one screen (nobody joined it from outside by accident)
          before.forEach(s => {
            const rest = s.filter(id => id !== touched);
            if (!rest.length) return;
            const at = rest.map(id => ids.indexOf(id)).sort((a, b) => a - b);
            if (at.some(i => i < 0)) { bad++; return; }
            for (let i = 1; i < at.length; i++) if (at[i] !== at[i-1] + 1) bad++;
            const home = after.find(a => a.includes(rest[0]));
            rest.forEach(id => { if (!home.includes(id)) bad++; });
          });
        }
      }
      console.log(JSON.stringify({bad, steps}));
    """
    result = json.loads(run_model(script))
    assert result == {"bad": 0, "steps": 400 * 40}


# --- the server rebuilds groups from the switches -------------------------------------------------------

def fields_joined(app, th, joined, titles=("A", "B", "C", "D")):
    """Editor fields where `joined` lists 1-based positions whose switch is on."""
    data = editor_fields(app, th, [(t, False, [(t + "1", "", "")]) for t in titles])
    for index in joined:
        data.add("pos_join", str(index))
    return data


def test_form_to_ballot_assigns_group_numbers_from_the_switches():
    from werkzeug.datastructures import MultiDict
    pairs = [("pos_title", t) for t in "ABCDE"] + [("pos_group", "")] * 0
    pairs += [("pos_count", "1")] * 5
    pairs += [("cand_label", t + "1") for t in "ABCDE"] + [("cand_image_path", "")] * 5 + [("cand_image_sha256", "")] * 5
    pairs += [("pos_join", "3"), ("pos_join", "5")]
    ballot, problem = ballot_form.form_to_ballot(MultiDict(pairs))
    assert problem is None
    # screens: [A] [B C] [D E] -> groups None, 2, 2, 3, 3
    assert [p.get("group") for p in ballot] == [None, 2, 2, 3, 3]
    assert [p["display_order"] for p in ballot] == [1, 2, 3, 4, 5]


def test_server_groups_runs_and_leaves_single_screens_without_a_group(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = client.post("/admin/ballot", data=fields_joined(app, th, [2, 3]))      # A+B+C together, D alone
    assert res.status_code == 303
    saved = stored(app, th)
    assert [p["group"] for p in saved] == [1, 1, 1, None]
    res = client.post("/admin/ballot", data=fields_joined(app, th, [4]))        # C and D together on screen 3
    assert [p["group"] for p in stored(app, th)] == [None, None, 3, 3]


def test_server_numbers_two_separate_runs_by_their_screen_number(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = client.post("/admin/ballot", data=fields_joined(app, th, [2, 4], titles=("A", "B", "C", "D")))
    assert res.status_code == 303
    # screens: [A B] [C D] -> screen 1 and screen 2 -> groups 1 and 2
    assert [p["group"] for p in stored(app, th)] == [1, 1, 2, 2]


def test_no_switch_gives_every_position_its_own_screen_as_before(web):
    app, client, static = web
    th = _admin_token(app, client)
    assert client.post("/admin/ballot", data=fields_joined(app, th, [])).status_code == 303
    saved = stored(app, th)
    assert [p["group"] for p in saved] == [None, None, None, None]
    assert [len(s) for s in ballot_screens.build_screens(
        [{"id": i, "display_order": p["display_order"], "group": p["group"]} for i, p in enumerate(saved)])] == [1, 1, 1, 1]


@pytest.mark.parametrize("extra, fragment", [
    (["1"], "first position"),
    (["0"], "incomplete"),
    (["9"], "incomplete"),
    (["x"], "incomplete"),
    (["-2"], "incomplete"),
    ([""], "incomplete"),
])
def test_tampered_switches_are_refused_and_change_nothing(web, extra, fragment):
    app, client, static = web
    th = _admin_token(app, client)
    before = stored(app, th)
    res = client.post("/admin/ballot", data=fields_joined(app, th, extra))
    assert res.status_code == 200 and fragment in res.get_data(as_text=True)
    assert stored(app, th) == before


def test_the_old_screen_number_field_is_gone_and_a_stray_one_is_ignored(web):
    app, client, static = web
    th = _admin_token(app, client)
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'name="pos_group"' not in page and "Shared screen number" not in page
    # T292: the switch is gone from the position cards; the Screens card is the only control
    assert "Show on the same screen as the position above" not in page and 'id="screens-card"' in page
    data = fields_joined(app, th, [])
    for _ in range(4):
        data.add("pos_group", "7")
    assert client.post("/admin/ballot", data=data).status_code == 303
    assert [p["group"] for p in stored(app, th)] == [None] * 4      # the stray field decides nothing


def ballot_hash():
    """The ballot fingerprint exactly as the database computes it (`internal_ballot_hash`, used by freeze and open)."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute("SELECT internal_ballot_hash((SELECT id FROM election LIMIT 1))").fetchone()[0]


def test_group_meaning_and_the_ballot_hash_are_unchanged(web):
    # The same ballot saved through the text box (explicit groups) and through the switches
    # gives the same stored positions, so anything derived from them (the hash) is the same.
    app, client, static = web
    th = _admin_token(app, client)
    client.post("/admin/ballot", data=fields_joined(app, th, [2, 4]))
    via_form = stored(app, th)
    text = json.dumps([{"title": p["title"], "display_order": p["display_order"], "group": p["group"],
                        "choices": [{"label": c["label"], "display_order": c["display_order"]} for c in p["choices"]]}
                       for p in via_form])
    client.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": text})
    assert stored(app, th) == via_form                 # the text path stored the same positions, groups included
    # The database's own fingerprint of the ballot (`internal_ballot_hash`, the one freeze publishes) covers titles,
    # labels, orders, picture digests and the row ids. Each save makes new ids, so two saves never share a hash;
    # what T287 promises is that the screen groups are NOT part of it. Prove that on the stored rows themselves:
    before = ballot_hash()
    assert re.fullmatch(r"[0-9a-f]{64}", before) and ballot_hash() == before            # stable for the same rows
    assert any(p["group"] for p in via_form)                                              # the ballot really has groups
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE position SET screen_group = NULL")
        assert ballot_hash() == before                                                    # groups removed: same hash
        conn.execute("UPDATE position SET screen_group = display_order")
        assert ballot_hash() == before                                                    # other groups: same hash
        # The call is meaningful: a candidate's label is part of it.
        conn.execute("UPDATE choice SET label = label || ' x' WHERE id = (SELECT id FROM choice ORDER BY id LIMIT 1)")
        assert ballot_hash() != before


# --- editor display ----------------------------------------------------------------------------------

def test_editor_shows_read_only_screen_numbers_and_switch_state_from_the_saved_ballot(web):
    app, client, static = web
    th = _admin_token(app, client)
    client.post("/admin/ballot", data=fields_joined(app, th, [2, 4]))
    page = client.get("/admin/ballot").get_data(as_text=True)
    cards = page.split('<fieldset class="editor-position"')[1:5]
    assert len(cards) == 4
    assert [bool(re.search(r'name="pos_join"[^>]*checked', c)) for c in cards] == [False, True, False, True]
    assert [re.search(r'class="screen-label">(Screen \d+)<', c).group(1) for c in cards] == [
        "Screen 1", "Screen 1", "Screen 2", "Screen 2"]
    assert 'name="pos_group"' not in page


def test_non_adjacent_saved_groups_show_a_notice_and_are_not_reordered(web):
    app, client, static = web
    th = _admin_token(app, client)
    text = json.dumps([
        {"title": "A", "display_order": 1, "group": 1, "choices": [{"label": "a", "display_order": 1}]},
        {"title": "B", "display_order": 2, "choices": [{"label": "b", "display_order": 1}]},
        {"title": "C", "display_order": 3, "group": 1, "choices": [{"label": "c", "display_order": 1}]},
    ])
    client.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": text})
    before = stored(app, th)
    assert [p["group"] for p in before] == [1, None, 1]
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert "not next to each other" in page and "A" in page and "C" in page
    # the stored ballot (and so the voters' screens) was not touched by looking at it
    assert stored(app, th) == before
    # the editor lists positions in the saved order
    assert re.findall(r'name="pos_title" value="([^"]*)"', page)[:3] == ["A", "B", "C"]
    # a clean ballot shows no such notice
    client.post("/admin/ballot", data=fields_joined(app, th, [2]))
    assert "not next to each other" not in client.get("/admin/ballot").get_data(as_text=True)


def test_helper_finds_non_adjacent_groups_and_derives_switches():
    pos = [{"group": 1}, {"group": 1}, {"group": None}, {"group": 2}, {"group": 1}]
    assert ballot_screens.joins_from_positions(pos) == [False, True, False, False, False]
    assert ballot_screens.nonadjacent_groups(pos) == [1]
    assert ballot_screens.nonadjacent_groups([{"group": 1}, {"group": 1}, {"group": 2}]) == []
    assert ballot_screens.nonadjacent_groups([]) == []
