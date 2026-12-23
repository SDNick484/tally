"""Alerts for new keys, new models, and spend on keys that are not active."""

from datetime import UTC, datetime, timedelta

import pytest

from tally import alerts, db
from tally.admin_api import ApiKey
from tally.cycle import to_text
from tally.settings import Settings, SettingsError
from tally.summary import summary

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
USD = 1_000_000
ALPHA, BETA, GAMMA = "apikey_test_alpha", "apikey_test_beta", "apikey_test_gamma"
NAMES = {ALPHA: "cookbooks", BETA: "woodshed", GAMMA: "cookbooks-ask"}
OLD, RECENT = "2026-11-01", "2026-11-18"
SONNET, HAIKU, OPUS = "claude-sonnet-5-6", "claude-haiku-5-5", "claude-opus-5-6"


class Ledger:
    def __init__(self, settings, conn):
        self.settings, self.conn = settings, conn
        self.keys()

    def keys(self, when=NOW, **statuses):
        """Save the keys as a sync at ``when`` would, all active unless given."""
        status = {"cookbooks": "active", "woodshed": "active", "cookbooks-ask": "active"}
        status.update({name.replace("_", "-"): value for name, value in statuses.items()})
        db.save_api_keys(
            self.conn, [ApiKey(k, name, status[name]) for k, name in NAMES.items()], when
        )

    def cost(self, day, key=ALPHA, model=SONNET, micro=USD, hour=12):
        self.conn.execute(
            "INSERT OR REPLACE INTO cost_hourly VALUES (?, ?, ?, ?, 0, 1)",
            (f"{day}T{hour:02d}:00:00Z", key, model, micro),
        )

    def record(self, now=NOW):
        """The new-usage alerts that are sent."""
        return [
            a
            for a in alerts.record(self.conn, self.settings, now)
            if a.send and a.key.startswith(("new_", "inactive_"))
        ]

    def sent(self, now=NOW):
        return [a.key for a in self.record(now)]

    def stored(self):
        return {row["key"] for row in self.conn.execute("SELECT key FROM alerts")}


@pytest.fixture
def ledger(make_settings):
    contexts = []

    def make(**env):
        settings = make_settings(ALERT_THRESHOLDS="1000", **env)
        context = db.connect(settings.db_path)
        contexts.append(context)
        return Ledger(settings, context.__enter__())

    yield make
    for context in contexts:
        context.__exit__(None, None, None)


def aged(book):
    """Spend that started long enough ago to be old news, and is recorded."""
    book.cost(OLD)
    assert book.sent() == []
    return book


def test_a_new_key_once(ledger):
    book = aged(ledger())
    book.cost(RECENT, BETA, HAIKU, 2 * USD)
    book.cost(RECENT, BETA, OPUS, hour=13)
    (alert,) = book.record()
    assert alert.key == f"new_key:{BETA}"
    assert alert.title == "New API key: woodshed"
    assert alert.message == (
        f"The API key woodshed has spent for the first time: 3.00 USD so far, on {HAIKU}, {OPUS}."
    )
    book.cost("2026-11-19", BETA, HAIKU)
    assert book.sent() == []


def test_a_key_without_a_name(ledger):
    book = aged(ledger())
    book.cost(RECENT, "apikey_test_delta")
    (alert,) = book.record()
    assert alert.title == "New API key: apikey_test_delta"


def test_several_new_keys_make_one_notification(ledger):
    book = aged(ledger())
    book.cost(RECENT, BETA, micro=2 * USD)
    book.cost(RECENT, GAMMA)
    (alert,) = book.record()
    assert alert.title == "2 new API keys"
    assert alert.message == (
        "These API keys have spent for the first time: "
        "cookbooks-ask (1.00 USD), woodshed (2.00 USD)."
    )
    assert {f"new_key:{BETA}", f"new_key:{GAMMA}"} <= book.stored()
    assert book.sent() == []
    (listed,) = summary(book.conn, book.settings, NOW)["alerts"]
    assert listed["title"] == "2 new API keys"


def test_a_new_model_once(ledger):
    book = aged(ledger())
    book.cost(RECENT, model=OPUS)
    (alert,) = book.record()
    assert alert.key == f"new_model:cookbooks:{OPUS}"
    assert alert.title == f"New model for cookbooks: {OPUS}"
    assert alert.message.endswith(f"Before, it used: {SONNET}.")
    book.cost("2026-11-19", model=OPUS)
    assert book.sent() == []


def test_an_empty_model_is_ignored(ledger):
    book = aged(ledger())
    book.cost(RECENT, model="")
    assert book.sent() == []
    assert not any(
        key.startswith("new_model:cookbooks:") and key[-1] == ":" for key in book.stored()
    )


def test_unattributed_spend(ledger):
    book = ledger()
    book.cost(OLD, "")
    assert book.sent() == []
    book.cost(RECENT, "", OPUS)
    assert book.sent() == [f"new_model:unattributed:{OPUS}"]
    assert "new_key:" not in book.stored()


def test_a_new_key_under_an_old_app_sends_only_the_key(ledger):
    book = aged(ledger(APP_ALIASES="cookbooks-ask=cookbooks"))
    book.cost(RECENT, GAMMA, OPUS)
    assert book.sent() == [f"new_key:{GAMMA}"]
    assert f"new_model:cookbooks:{OPUS}" in book.stored()
    assert book.sent() == []


def test_an_old_key_on_the_same_new_model_is_news(ledger):
    book = aged(ledger(APP_ALIASES="cookbooks-ask=cookbooks"))
    book.cost(RECENT, GAMMA, OPUS)
    book.cost(RECENT, ALPHA, OPUS, hour=13)
    assert book.sent() == [f"new_key:{GAMMA}", f"new_model:cookbooks:{OPUS}"]


def test_a_new_app_is_not_a_new_model(ledger):
    """A key renamed just after its first spend: its app has no earlier model."""
    book = aged(ledger())
    book.cost(RECENT, BETA)
    book.record()
    book.settings = Settings.from_env({"APP_ALIASES": "woodshed=matinee"})
    assert book.sent() == []


def test_an_alias_or_a_rename_does_not_announce_old_models(ledger, make_settings):
    book = aged(ledger())
    book.cost(OLD, BETA, OPUS)
    book.record()
    book.settings = make_settings(APP_ALIASES="woodshed=cookbooks")
    assert book.sent() == []
    db.save_api_keys(book.conn, [ApiKey(ALPHA, "recipes", "active")], NOW)
    assert book.sent() == []
    assert f"new_model:recipes:{SONNET}" in book.stored()


def test_names_with_colons_do_not_share_a_key(ledger):
    book = ledger(APP_ALIASES="cookbooks=a:b,woodshed=a,cookbooks-ask=a%3Ab")
    book.cost(OLD, ALPHA, "c")
    book.cost(OLD, BETA, "b:c")
    book.cost(OLD, GAMMA, "c")
    book.record()
    assert {k for k in book.stored() if k.startswith("new_model:")} == {
        "new_model:a%3Ab:c",
        "new_model:a:b:c",
        "new_model:a%253Ab:c",
    }


@pytest.mark.parametrize(
    ("first", "new", "raised"),
    [
        ("2026-11-12", "2026-11-18", False),  # the ledger was 6 days old
        ("2026-11-11", "2026-11-18", True),  # 7 days
        ("2026-10-01", "2026-11-12", False),  # first cost more than 7 days ago
    ],
)
def test_the_quiet_period(ledger, first, new, raised):
    book = ledger()
    book.cost(first)
    book.cost(new, BETA)
    assert (book.sent() == [f"new_key:{BETA}"]) is raised
    assert f"new_key:{BETA}" in book.stored()
    assert book.sent(NOW + timedelta(days=30)) == []


def test_an_upgraded_database_sends_no_old_news(ledger):
    book = ledger()
    for key in NAMES:
        book.cost(OLD, key)
        book.cost(RECENT, key)
    assert book.sent() == []
    assert {f"new_key:{key}" for key in NAMES} <= book.stored()


def test_a_backfill_sends_nothing(ledger):
    book = ledger()
    book.cost(RECENT)
    assert book.sent() == []
    book.cost("2026-09-01", BETA, OPUS)
    book.cost("2026-09-01", ALPHA, HAIKU)
    assert book.sent() == []


def test_a_revision_does_not_repeat_an_alert(ledger):
    book = aged(ledger())
    book.cost(RECENT, BETA)
    assert book.sent() == [f"new_key:{BETA}"]
    book.conn.execute("DELETE FROM cost_hourly WHERE api_key_id = ?", (BETA,))
    assert book.sent() == []
    book.cost("2026-11-19", BETA)
    assert book.sent() == []


def test_turned_off_and_on_again(ledger, make_settings):
    book = aged(ledger(ALERT_NEW_USAGE="0"))
    book.keys(NOW - timedelta(days=5), woodshed="inactive")
    book.cost(RECENT, BETA)
    book.cost(RECENT, model=OPUS)
    assert book.sent() == []
    book.settings = make_settings()
    assert book.sent() == []


def test_the_setting():
    assert Settings.from_env({}).alert_new_usage is True
    assert Settings.from_env({"ALERT_NEW_USAGE": "0"}).alert_new_usage is False
    for bad in ("yes", "2", "true", "01"):
        with pytest.raises(SettingsError, match="ALERT_NEW_USAGE must be 1"):
            Settings.from_env({"ALERT_NEW_USAGE": bad})


def status_since(book, key=BETA):
    row = book.conn.execute("SELECT status_since FROM api_keys WHERE id = ?", (key,)).fetchone()
    return row[0]


def test_status_since(ledger):
    book = ledger()
    assert status_since(book) == to_text(NOW)
    book.keys(NOW + timedelta(hours=1))
    assert status_since(book) == to_text(NOW)
    book.keys(NOW + timedelta(hours=2), woodshed="inactive")
    book.keys(NOW + timedelta(hours=3), woodshed="inactive")
    assert status_since(book) == to_text(NOW + timedelta(hours=2))


def test_the_migration_leaves_status_since_unknown(make_settings, monkeypatch):
    path = make_settings().db_path
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:3])
        with db.connect(path) as conn:
            conn.execute(
                "INSERT INTO api_keys VALUES (?, 'woodshed', 'inactive', '2026-01-01T00:00:00Z')",
                (BETA,),
            )
    with db.connect(path) as conn:
        assert conn.execute("SELECT status_since FROM api_keys").fetchone()[0] is None
        db.save_api_keys(conn, [ApiKey(BETA, "woodshed", "inactive")], NOW)
        assert conn.execute("SELECT status_since FROM api_keys").fetchone()[0] == to_text(NOW)


@pytest.mark.parametrize("status", ["inactive", "archived"])
def test_spend_on_a_key_that_is_not_active(ledger, status):
    book = ledger()
    book.cost(OLD, BETA)
    book.record()
    book.keys(datetime(2026, 11, 17, 12, 30, tzinfo=UTC), woodshed=status)
    book.cost(RECENT, BETA, hour=12)  # within the 24 hours of grace
    assert book.sent() == []
    book.cost(RECENT, BETA, micro=2 * USD, hour=13)
    (alert,) = book.record()
    assert alert.key == f"inactive_key:2026-11-01:{BETA}"
    assert alert.title == f"Spend on an {status} API key: woodshed"
    assert alert.severity == "alert"
    assert "2026-11-17 12:30 UTC" in alert.message and "2.00 USD" in alert.message
    book.cost("2026-11-19", BETA)
    assert book.sent() == []

    book.cost("2026-12-02", BETA)
    december = datetime(2026, 12, 3, tzinfo=UTC)
    assert book.sent(december) == [f"inactive_key:2026-12-01:{BETA}"]


def test_late_data_belongs_to_its_own_cycle(ledger):
    book = ledger()
    book.cost(OLD, BETA)
    book.keys(datetime(2026, 11, 1, tzinfo=UTC), woodshed="inactive")
    book.cost("2026-11-30", BETA, hour=23)
    assert book.sent(datetime(2026, 12, 1, 4, tzinfo=UTC)) == [f"inactive_key:2026-11-01:{BETA}"]


def test_old_spend_on_an_inactive_key_is_quiet(ledger):
    book = ledger()
    book.keys(datetime(2026, 10, 1, tzinfo=UTC), woodshed="inactive")
    book.cost("2026-11-12", BETA)
    assert book.sent() == []


def test_a_reactivated_key_is_quiet(ledger):
    book = ledger()
    book.cost(OLD, BETA)
    book.keys(datetime(2026, 11, 2, tzinfo=UTC), woodshed="archived")
    book.keys(NOW)
    book.cost(RECENT, BETA)
    assert book.sent() == []
