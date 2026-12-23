"""Soft budgets per app: the setting, the summary, the alerts, the page, and the MCP text."""

from datetime import UTC, datetime

import pytest

from tally import alerts, db, page
from tally.admin_api import ApiKey
from tally.settings import Settings, SettingsError
from tally.summary import as_text, summary

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
USD = 1_000_000
KEYS = [
    ApiKey("apikey_test_alpha", "cookbooks", "active"),
    ApiKey("apikey_test_beta", "woodshed", "active"),
    ApiKey("apikey_test_gamma", "cookbooks-ask", "active"),
]
ALPHA, BETA, GAMMA = (key.id for key in KEYS)


class Ledger:
    def __init__(self, settings, conn):
        self.settings, self.conn = settings, conn
        db.save_api_keys(conn, KEYS, NOW)

    def cost(self, micro, key=ALPHA, day="2026-11-02"):
        self.conn.execute(
            "INSERT OR REPLACE INTO cost_hourly VALUES (?, ?, 'claude-haiku-5-5', ?, 0, 1)",
            (f"{day}T12:00:00Z", key, micro),
        )

    def data(self, period="cycle"):
        return summary(self.conn, self.settings, NOW, period)

    def app(self, name, period="cycle"):
        (found,) = [a for a in self.data(period)["by_app"] if a["name"] == name]
        return found

    def keys(self, now=NOW):
        """The budget keys that are new, and those among them that are sent."""
        found = [a for a in alerts.record(self.conn, self.settings, now) if "budget" in a.key]
        return [a.key for a in found], [a.key for a in found if a.send]

    def page(self):
        text = page.render(self.data(), self.settings, NOW, set())
        return " ".join(text.split())


@pytest.fixture
def ledger(make_settings):
    """A function from settings to an open ledger."""
    contexts = []

    def make(**env):
        env = {"ANTHROPIC_ADMIN_KEY": "made-up", "ALERT_THRESHOLDS": "1000", **env}
        settings = make_settings(**env)
        context = db.connect(settings.db_path)
        contexts.append(context)
        return Ledger(settings, context.__enter__())

    yield make
    for context in contexts:
        context.__exit__(None, None, None)


@pytest.fixture
def app_context(make_settings):
    """The page is a Flask template, so rendering it needs the app."""
    from tally.app import create_app

    with create_app(make_settings()).app_context():
        yield


def test_parsing():
    settings = Settings.from_env(
        {"APP_BUDGETS": " cookbooks = 30 ,woodshed=7.50, a=b=0.000001, idle=0 ,"}
    )
    assert settings.app_budgets == {
        "cookbooks": 30 * USD,
        "woodshed": 7_500_000,
        "a=b": 1,
        "idle": 0,
    }
    assert Settings.from_env({}).app_budgets == {}


@pytest.mark.parametrize(
    "entry",
    [
        "cookbooks",
        "cookbooks=",
        "=30",
        "cookbooks=lots",
        "cookbooks=$30",
        "cookbooks=-1",
        "cookbooks=NaN",
        "cookbooks=Infinity",
        "cookbooks=1e999999999",
    ],
)
def test_a_bad_entry_is_named(entry):
    with pytest.raises(SettingsError) as caught:
        Settings.from_env({"APP_BUDGETS": f"woodshed=15,{entry}"})
    assert "APP_BUDGETS" in str(caught.value)
    assert repr(entry) in str(caught.value)


def test_an_app_given_twice_is_refused():
    with pytest.raises(SettingsError, match="'cookbooks' twice.*'cookbooks=31'"):
        Settings.from_env({"APP_BUDGETS": "cookbooks=30, cookbooks=31"})


def test_summary_fields(ledger):
    book = ledger(APP_BUDGETS="cookbooks=30,matinee=5,unattributed=2")
    book.cost(12_340_000)
    book.cost(3 * USD, BETA)
    book.cost(USD, "")
    spent = book.app("cookbooks")
    assert (spent["budget_usd"], spent["budget_micro_usd"]) == ("30.00", 30 * USD)
    assert spent["budget_used"] == 0.4113
    idle = book.app("matinee")
    assert (idle["micro_usd"], idle["requests"], idle["share"]) == (0, 0, 0.0)
    assert (idle["budget_usd"], idle["budget_used"], idle["kinds"]) == ("5.00", 0.0, [])
    assert book.app("unattributed")["budget_used"] == 0.5
    other = book.app("woodshed")
    assert other["budget_usd"] is other["budget_micro_usd"] is other["budget_used"] is None
    assert [a["name"] for a in book.data()["by_app"]] == [
        "cookbooks",
        "woodshed",
        "unattributed",
        "matinee",
    ]


def test_an_aliased_app(ledger):
    book = ledger(APP_ALIASES="cookbooks-ask=cookbooks", APP_BUDGETS="cookbooks=10")
    book.cost(4 * USD)
    book.cost(5 * USD, GAMMA)
    assert book.app("cookbooks")["budget_used"] == 0.9
    assert book.keys()[1] == ["app_budget:2026-11-01:cookbooks:80"]


def test_each_threshold_once_a_cycle(ledger):
    book = ledger(APP_BUDGETS="cookbooks=30")
    book.cost(24 * USD - 1)
    assert book.app("cookbooks")["budget_used"] == 0.8  # rounded, and not yet there
    assert book.keys() == ([], [])
    book.cost(24 * USD)
    assert book.keys() == (["app_budget:2026-11-01:cookbooks:80"],) * 2
    assert book.keys() == ([], [])
    book.cost(6 * USD, day="2026-11-03")
    assert book.keys() == (["app_budget:2026-11-01:cookbooks:100"],) * 2
    assert book.keys() == ([], [])

    december = datetime(2026, 12, 5, tzinfo=UTC)
    book.cost(25 * USD, day="2026-12-02")
    assert book.keys(december) == (["app_budget:2026-12-01:cookbooks:80"],) * 2


def test_both_thresholds_in_one_sync_send_one(ledger):
    book = ledger(APP_BUDGETS="cookbooks=30")
    book.cost(31 * USD)
    assert book.keys() == (
        ["app_budget:2026-11-01:cookbooks:80", "app_budget:2026-11-01:cookbooks:100"],
        ["app_budget:2026-11-01:cookbooks:100"],
    )
    (listed,) = book.data()["alerts"]
    assert listed == {
        "created_at": "2026-11-20T12:00:00Z",
        "title": "Budget at 100 percent: cookbooks",
        "message": "cookbooks has spent 31.00 USD of its 30.00 USD budget, "
        "11 days left in the cycle.",
        "severity": "alert",
    }


def test_a_name_with_a_colon(ledger):
    book = ledger(APP_BUDGETS="a:80=1,a=1", APP_ALIASES="cookbooks=a:80,woodshed=a")
    book.cost(USD)
    book.cost(USD, BETA)
    assert sorted(book.keys()[0]) == [
        "app_budget:2026-11-01:a:100",
        "app_budget:2026-11-01:a:80",
        "app_budget:2026-11-01:a:80:100",
        "app_budget:2026-11-01:a:80:80",
    ]


def test_a_budget_of_zero(ledger, app_context):
    book = ledger(APP_BUDGETS="cookbooks=0")
    assert book.app("cookbooks")["budget_used"] is None
    assert book.keys() == ([], [])
    assert "0.00 of 0.00 budget</span>" in book.page()
    assert "Alert:" not in book.page()
    book.cost(1)
    assert book.app("cookbooks")["budget_used"] is None
    assert book.keys()[1] == ["app_budget:2026-11-01:cookbooks:100"]
    assert "Alert: over budget." in book.page()


@pytest.mark.parametrize(
    ("micro", "level", "percent", "words"),
    [
        (12_340_000, "", 41, None),
        (23_999_999, "", 79, None),
        (24 * USD, "warning", 80, "Warning: near budget."),
        (30 * USD, "alert", 100, "Alert: budget reached."),
        (33 * USD, "alert", 110, "Alert: over budget."),
    ],
)
def test_page_levels(ledger, app_context, micro, level, percent, words):
    book = ledger(APP_BUDGETS="cookbooks=30")
    book.cost(micro)
    book.cost(micro, BETA)
    text = book.page()
    spent = book.app("cookbooks")["usd"]
    assert f"{spent} of 30.00 budget, {percent}%" in text
    # The bar's length is still the share of all spend: half here.
    classes = f"fill w-50 {level}" if level else "fill w-50"
    assert f'class="{classes}"' in text
    assert 'class="fill w-50"' in text  # woodshed, which has no budget
    if words:
        assert words in text
    else:
        assert "Warning:" not in text and "Alert:" not in text


def test_page_without_budgets(ledger, app_context):
    book = ledger()
    book.cost(90 * USD)
    text = book.page()
    assert "budget" not in text
    assert 'class="fill w-100"' in text


def test_an_idle_app_is_on_the_page_but_not_in_the_breakdown(ledger, app_context):
    book = ledger(APP_BUDGETS="matinee=5")
    book.cost(USD)
    text = book.page()
    assert "0.00 of 5.00 budget, 0%" in text
    assert "<h3>cookbooks</h3>" in text and "<h3>matinee</h3>" not in text


@pytest.mark.parametrize(("budgets", "said"), [("a=60,b=40", False), ("a=60,b=40.01", True)])
def test_budgets_over_the_credit(ledger, app_context, budgets, said):
    text = ledger(APP_BUDGETS=budgets).page()
    line = "The budgets add up to 100.01 USD, more than the 100.00 USD credit."
    assert (line in text) is said
    assert ("budgets add up" in text) is said


def test_text_names_the_apps_over_budget(ledger):
    book = ledger(APP_BUDGETS="cookbooks=30,woodshed=15,matinee=0")
    book.cost(30 * USD)
    book.cost(15_010_000, BETA)
    lines = as_text(book.data()).split("\n")
    assert "Top apps: cookbooks 30.00 USD, woodshed 15.01 USD" in lines
    # At its budget is not over it.
    assert "Over budget: woodshed 15.01 of 15.00 USD" in lines


def test_text_without_anything_over(ledger):
    book = ledger(APP_BUDGETS="matinee=5")
    text = as_text(book.data())
    assert "Top apps: none" in text
    assert "budget" not in text


def test_the_previous_cycle_uses_the_present_budgets(ledger):
    book = ledger(APP_BUDGETS="cookbooks=10")
    book.cost(11 * USD, day="2026-10-02")
    assert book.app("cookbooks", "previous")["budget_used"] == 1.1
    assert book.app("cookbooks")["budget_used"] == 0.0
    text = as_text(book.data("previous"), period="previous")
    assert "Over today's budget: cookbooks 11.00 of 10.00 USD" in text
    assert book.keys() == ([], [])  # alerts are for the current cycle only
