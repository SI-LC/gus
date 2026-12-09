"""What the watchlist run is told is waiting: a company never scored is asked for by name, ahead of the profiles that
have only gone out of date, and neither list is longer than one run gets through."""
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from radar import companies

LONG_AGO = str(date.today() - timedelta(days=90))
LAST_WEEK = str(date.today() - timedelta(days=7))


def due(made_up):
    with mock.patch.object(companies, "load", lambda: made_up), mock.patch.object(companies, "no_board", lambda c: []):
        return companies.due()


class NeverScored(unittest.TestCase):
    def test_a_company_added_straight_to_watched_is_waiting_to_be_scored(self):
        got = due({"Acme": {"status": "watched", "source": "manual", "added": LAST_WEEK, "board": "ashby:acme"},
                   "Bolt": {"status": "watched", "fit": 8, "assessed": LAST_WEEK}})
        self.assertEqual(got["unscored"], ["Acme"])
        self.assertEqual(got["stale"], [], "a company with no score isn't also in the list of old profiles")

    def test_one_already_looked_at_and_left_without_a_score_is_not_asked_for_again(self):
        got = due({"Pear": {"status": "watched", "assessed": LAST_WEEK, "fit_why": "A job board, not a company"}})
        self.assertEqual(got["unscored"], [])

    def test_a_neighbour_needs_no_score_and_is_never_out_of_date(self):
        got = due({"Cove": {"status": "watched", "sector": "neighbour", "neighbour_of": "Bolt", "added": LONG_AGO}})
        self.assertEqual((got["unscored"], got["stale"]), ([], []))

    def test_a_removed_company_is_left_alone(self):
        got = due({"Acme": {"status": "watched", "vetoed": True}})
        self.assertEqual(got["unscored"], [])

    def test_your_own_come_first_then_whoever_has_waited_longest(self):
        got = due({"Old": {"status": "watched", "added": LONG_AGO},
                   "New by hand": {"status": "watched", "source": "manual", "added": LAST_WEEK},
                   "Old by hand": {"status": "watched", "source": "manual", "added": LONG_AGO},
                   "Loved": {"status": "watched", "favourite": True, "added": LAST_WEEK}})
        self.assertEqual(got["unscored"], ["Loved", "Old by hand", "New by hand", "Old"])

    def test_a_run_is_handed_no_more_than_it_gets_through_and_told_how_many_wait(self):
        many = {f"Co {i:03}": {"status": "watched", "added": LONG_AGO} for i in range(companies.UNSCORED_PER_RUN + 7)}
        got = due(many)
        self.assertEqual(len(got["unscored"]), companies.UNSCORED_PER_RUN)
        self.assertEqual(got["waiting"]["unscored"], 7)


class OutOfDate(unittest.TestCase):
    def test_the_oldest_profiles_come_first_and_the_rest_wait(self):
        many = {f"Co {i:03}": {"status": "watched", "fit": 7, "assessed": str(date.today() - timedelta(days=40 + i))}
                for i in range(companies.STALE_PER_RUN + 5)}
        got = due(many)
        self.assertEqual(len(got["stale"]), companies.STALE_PER_RUN)
        self.assertEqual(got["stale"][0], f"Co {companies.STALE_PER_RUN + 4:03}", "the one assessed longest ago")
        self.assertEqual(got["waiting"]["stale"], 5)

    def test_a_profile_refreshed_since_it_was_scored_is_not_out_of_date(self):
        self.assertEqual(due({"Bolt": {"status": "watched", "fit": 8, "assessed": LONG_AGO, "updated": LAST_WEEK}})["stale"], [])

    def test_a_fresh_profile_is_not_out_of_date(self):
        self.assertEqual(due({"Bolt": {"status": "watched", "fit": 8, "assessed": LAST_WEEK}})["stale"], [])


class Playbook(unittest.TestCase):
    def test_the_watchlist_run_is_told_to_score_them(self):
        words = (Path(__file__).parent.parent / "prompts" / "watchlist.md").read_text()
        self.assertIn("`unscored`", words)


if __name__ == "__main__":
    unittest.main()
