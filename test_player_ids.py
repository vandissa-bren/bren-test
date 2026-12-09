from player_ids import Resolver, avatar_id, stand_in_id


def test_avatar_carries_the_id():
    assert avatar_id("https://paybycourts1.s3.amazonaws.com/uploads/user/avatar/1234567/me.jpg") == 1234567
    assert avatar_id("") is None and avatar_id(None) is None


def test_order_of_evidence():
    r = Resolver({"sam lee": {111}, "jo park": {222, 333}}, {222: 3.1, 333: 3.6})
    # PlayByPoint's own id first, then the avatar, then the name
    assert r.id_for({"id": 9, "name": "Sam Lee"}) == 9
    assert r.id_for({"name": "Sam Lee", "avatar": "x/uploads/user/avatar/4444444/a.png"}) == 4444444
    assert r.id_for({"name": "  sam   LEE "}) == 111
    # a shared name, told apart by DUPR
    assert r.id_for({"name": "Jo Park", "rating": "3.55"}) == 333
    # a shared name with no DUPR to go on: a stand-in, not a guess
    assert r.id_for({"name": "Jo Park"}) == stand_in_id("Jo Park") < 0
    assert r.how["by name"] == 1 and r.how["from avatar"] == 1 and r.how["by name and rating"] == 1


def test_new_players_keep_one_stand_in():
    r = Resolver()
    a = r.id_for({"name": "New Person"})
    assert a < 0 and r.id_for({"name": "new person"}) == a
    assert stand_in_id("New Person") == a                      # the same next run
    assert r.id_for({"name": ""}) is None
    out = r.with_ids([{"name": "New Person", "rating": None}, {"name": ""}])
    assert len(out) == 1 and out[0]["id"] == a


def test_guests_are_not_one_person():
    r = Resolver()
    assert r.id_for({"name": "Guest"}) is None and r.id_for({"name": "Guest 2"}) is None
    assert r.id_for({"name": "+1"}) is None
