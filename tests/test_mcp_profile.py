"""account_get_my_profile: the asker's own name, email, verified groups and student status."""
import httpx

from catix.innohassle import client, sport
from tests.test_mcp_action_details import identity, invoke  # noqa: F401 - the identity fixture

EMAIL = "i.ivanov@innopolis.university"


def stub(monkeypatch, *, name, groups, me, email=EMAIL):
    monkeypatch.setattr(client, "my_name_and_email", lambda token: (name, email))
    if isinstance(groups, Exception):
        def failing(token):
            raise groups
        monkeypatch.setattr(client, "my_student_groups", failing)
    else:
        monkeypatch.setattr(client, "my_student_groups", lambda token: groups)
    monkeypatch.setattr(sport, "me", lambda token: me)


def test_full_profile(identity, monkeypatch):
    stub(monkeypatch, name="Иванов Иван", groups=["B26-CSE-01"],
         me={"full_name": "Ivan Ivanov", "student_info": {"student_status": "Normal"}})
    for result in invoke("account_get_my_profile", {}):
        assert not result.is_error, result
        assert result.data == {"name": "Иванов Иван", "email": EMAIL, "study_groups": ["B26-CSE-01"],
                               "is_student": True, "student_status": "Normal"}


def test_an_unreadable_part_is_reported_and_student_status_is_not_guessed(identity, monkeypatch):
    stub(monkeypatch, name=None, groups=httpx.ConnectError("down"), me=None)
    for result in invoke("account_get_my_profile", {}, sport_token=None):
        assert result.data == {"name": None, "email": EMAIL,
                               "not_read": ["study groups: InNoHassle did not answer"]}


def test_sport_fills_the_missing_name_and_says_not_a_student(identity, monkeypatch):
    stub(monkeypatch, name=None, groups=[], me={"full_name": "Ivan Ivanov", "student_info": None})
    for result in invoke("account_get_my_profile", {}):
        assert result.data["name"] == "Ivan Ivanov"
        assert result.data["is_student"] is False


def test_a_refused_sign_in_is_an_error_to_sign_in_again(identity, monkeypatch):
    def refused(token):
        raise client.ServiceError(401, "x")
    monkeypatch.setattr(client, "my_name_and_email", refused)
    for result in invoke("account_get_my_profile", {}):
        assert "sign in" in result.data["error"]
