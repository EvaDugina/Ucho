from bot import users


def test_access_is_owner_only():
    assert users.allowed_ids() == {users.OWNER_TELEGRAM_ID}
    assert users.is_allowed(users.OWNER_TELEGRAM_ID)
    assert not users.is_allowed(users.OWNER_TELEGRAM_ID + 1)
