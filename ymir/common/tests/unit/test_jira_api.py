import pytest
from flexmock import flexmock

from ymir.common import jira_api


def _employee_group_user() -> dict:
    return {"groups": {"items": [{"name": "Red Hat Employee"}]}}


def _plain_user() -> dict:
    return {"groups": {"items": [{"name": "Some Other Group"}]}}


def _mock_user(user_data):
    async def _get(*args, **kwargs):
        return user_data

    flexmock(jira_api).should_receive("jira_api_get").replace_with(_get)


@pytest.mark.asyncio
async def test_is_rh_employee_true_for_employee_group_member():
    _mock_user(_employee_group_user())

    assert await jira_api.is_rh_employee("account-1") is True


@pytest.mark.asyncio
async def test_is_rh_employee_false_without_employee_group():
    _mock_user(_plain_user())

    assert await jira_api.is_rh_employee("account-1") is False


@pytest.mark.asyncio
async def test_is_rh_employee_fails_closed_on_empty_account_id():
    flexmock(jira_api).should_receive("jira_api_get").never()

    assert await jira_api.is_rh_employee("") is False


@pytest.mark.asyncio
async def test_is_rh_employee_fails_closed_on_jira_error():
    async def _error(*args, **kwargs):
        raise ConnectionError("jira is down")

    flexmock(jira_api).should_receive("jira_api_get").replace_with(_error)

    assert await jira_api.is_rh_employee("account-1") is False
